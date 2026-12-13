"""Project-sourced career summaries. Never reconstruct identities from names."""
from collections import defaultdict
import re
from urllib.parse import urlparse

import db

METRICS = ("matches", "goals", "assists", "yellow_cards", "red_cards", "mvp_count")
FORMATS = re.compile(r"(?<!\d)([5-8])\s*(?:[xх×]|на)\s*\1(?!\d)", re.IGNORECASE)
SEASONS = re.compile(r"(?<!\d)((?:19|20)\d{2})(?:\s*[/–—-]\s*((?:19|20)\d{2}|\d{2}))?(?!\d)")
PLAYER_PATH = re.compile(r"/(?:tournament\d+/)?player/(\d+)/?", re.IGNORECASE)


def number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.strip().isdecimal():
        return int(value.strip())
    return None


def profile_id(account, source):
    value = account.get("account_id") or account.get("player_id")
    if value is not None and str(value).isdecimal() and int(value) > 0:
        return str(int(value))
    url = scoped_url(account.get("player_url"), source)
    match = PLAYER_PATH.fullmatch(urlparse(url).path) if url else None
    return str(int(match[1])) if match and int(match[1]) > 0 else None


def scoped_url(value, source):
    if not isinstance(value, str):
        return None
    try:
        parts = urlparse(value)
        home = urlparse(source["base_url"])
        if (parts.scheme in {"http", "https"} and parts.hostname in {home.hostname, "www." + home.hostname}
                and not parts.username and not parts.password and parts.port in (None, 80, 443)):
            return value
    except (ValueError, TypeError):
        pass
    return None


def format_label(value, *context):
    value = str(value or "").strip()
    if value in {"5", "6", "7", "8"}:
        return f"{value}×{value}"
    text = " ".join(str(item) for item in (value, *context) if item)
    match = FORMATS.search(text)
    if match:
        return f"{match[1]}×{match[1]}"
    if re.search(r"\bфутзал\b", text, re.IGNORECASE):
        return "5×5"
    return None


def season_label(value, tournament_name):
    if isinstance(value, str) and value.strip():
        return value.strip()
    result = SEASONS.search(tournament_name or "")
    if not result:
        return None
    year, following = result.groups()
    if following and (int(following) % 100 - int(year) % 100) % 100 == 1:
        return f"{year}/{following[-2:]}"
    return year


def extract_stats(row, *, official=False):
    explicit = row.get("career_stats")
    explicit = explicit if isinstance(explicit, dict) else {}
    out = {}
    for key in METRICS:
        if row.get(f"{key}_known") is False:
            out[key] = None
        elif key in explicit:
            out[key] = number(explicit[key])
        else:
            value = number(row.get(key))
            # Old parsers used zero both for missing columns and for actual
            # zero. Only keep a legacy zero if it had explicit coverage.
            out[key] = value if official or value or row.get(f"{key}_known") is True else None
    return out


def _item(raw, *, source_id, player_id, source, detail, official=False, account_url=None, fallback_name=None, fetched_at=None):
    tournament_id = raw.get("tournament_id")
    tournament_id = str(tournament_id) if tournament_id not in (None, "") else None
    tournament = raw.get("tournament_name") or raw.get("division") or fallback_name
    fmt = format_label(raw.get("format"), raw.get("sport"), tournament)
    team = raw.get("team") or raw.get("team_name")
    return {
        "source_id": source_id, "player_id": player_id, "tournament_id": tournament_id,
        "tournament_name": tournament, "season": season_label(raw.get("season"), tournament),
        "format": fmt, "team": team, "detail": detail, "fetched_at": fetched_at,
        "source_url": scoped_url(raw.get("source_url") or raw.get("player_url"), source) or account_url,
        **extract_stats(raw, official=official),
    }


def _scope(row):
    team = " ".join(str(row.get("team") or "").casefold().replace("ё", "е").split())
    tour = row.get("tournament_id")
    return (str(tour), team) if tour else (row.get("tournament_name"), row.get("season"), team)


def _preferred(rows):
    """Use one authoritative version per tournament/club, not a sum."""
    grouped = defaultdict(list)
    for row in rows:
        grouped[_scope(row)].append(row)
    for group in grouped.values():
        # A fresh table/profile wins. For equal/unknown time prefer the record
        # that publishes more metrics. Never add numbers across two summaries.
        yield max(group, key=lambda item: (item.get("fetched_at") or 0,
                           sum(item[m] is not None for m in METRICS)))


def read_career_summaries(accounts, sources):
    output = []
    stored_tables = {}
    for account in accounts:
        source_id = account.get("source_id")
        source = sources.get(source_id)
        if not source:
            continue
        player_id = profile_id(account, source)
        if player_id is None:
            continue
        account_url = scoped_url(account.get("player_url"), source) or f'{source["base_url"]}/player/{player_id}'
        options = dict(source_id=source_id, player_id=player_id, source=source, account_url=account_url)
        preferred = []
        if source_id in {"ffge", "ekabyte"}:
            if source_id not in stored_tables:
                stored_tables[source_id] = db.get_source_snapshots(f"{source_id}:tournaments:v1")
            for tournament_id, (rows, timestamp) in stored_tables[source_id].items():
                if not isinstance(rows, list):
                    continue
                for row in rows:
                    if (not isinstance(row, dict) or profile_id(row, source) != player_id
                            or row.get("protocol_url") or "protocols_partial" in row):
                        continue
                    preferred.append(_item({**row, "tournament_id": tournament_id},
                                           detail="summary", fetched_at=timestamp, **options))
            cached = db.get_source_snapshot(source_id, f"profile-v1:{player_id}")
            if cached:
                value, timestamp = cached
                for row in ((value.get("profile") or {}).get("career_rows") or []):
                    if isinstance(row, dict):
                        preferred.append(_item(row, detail="summary" if row.get("tournament_id") else "club",
                                               official=True, fetched_at=timestamp, **options))

        # The selected account may contain source-backed club totals already
        # captured by the existing search. They are broad summaries, not
        # synthetic games; keep only the finest available slice per club.
        legacy_teams = [team for team in (account.get("teams") or []) if isinstance(team, dict)]
        active_clubs = {_scope(row)[-1] for row in preferred}
        for team in legacy_teams:
            if team.get("protocol_url") or "protocols_partial" in team:
                continue
            row = _item(team, detail="summary" if team.get("tournament_id") else "club", **options)
            if _scope(row)[-1] not in active_clubs and not (account.get("protocol_url") or account.get("career_contains_protocol_rows")):
                preferred.append(row)

        if not preferred and not (account.get("protocol_url") or account.get("protocol_matches")
                                  or account.get("career_contains_protocol_rows")):
            preferred.append(_item({**account, "team": None, "division": None, "tournament_name": None,
                                    "tournament_id": None}, detail="account", **options))
        output.extend(_preferred(preferred))
    return output
