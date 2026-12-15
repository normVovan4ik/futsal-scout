"""Project-sourced career summaries. Never reconstruct identities from names."""
from collections import defaultdict
import re
from urllib.parse import urlparse


METRICS = ("matches", "goals", "assists", "yellow_cards", "red_cards", "mvp_count")
FORMATS = re.compile(r"(?<!\d)(\d{1,2})\s*(?:[xх×*v]|на)\s*\1(?!\d)", re.IGNORECASE)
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
        return f"{match[1]}×{match[1]}" if 4 <= int(match[1]) <= 8 else None
    if re.search(r"\bфутзал\w*|мини[\s\-–‑]+футбол", text, re.IGNORECASE):
        return "5×5"
    return None


def season_label(value, tournament_name):
    if isinstance(value, str) and value.strip():
        return value.strip()
    title = tournament_name or ""
    for result in SEASONS.finditer(title):
        # A youth team's birth year is not the year the match took place.
        if re.match(r"\s*(?:г\.?\s*р\.?|год[ао]?\s+рожд)", title[result.end():], re.I):
            continue
        year, following = result.groups()
        if following and (int(following) % 100 - int(year) % 100) % 100 == 1:
            return f"{year}/{following[-2:]}"
        return year
    return None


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


def club_key(team):
    """For comparison only. Keep the publisher's spelling in every visible row."""
    return " ".join(str(team or "").casefold().replace("ё", "е").split())


def season_key(season):
    text = str(season or "").strip()
    pair = re.fullmatch(r"(?:19|20)?(\d{2})\s*[/–—-]\s*(?:19|20)?(\d{2})", text)
    if pair and (int(pair[2]) - int(pair[1])) % 100 == 1:
        return pair[1] + "/" + pair[2]
    return text


def _scope(row):
    team = club_key(row.get("team"))
    tour = row.get("tournament_id")
    return (str(tour), team) if tour else (row.get("tournament_name"), season_key(row.get("season")),
                                          row.get("format"), team)


def _preferred(rows):
    """Use the freshest known value per metric within the same tournament/club."""
    grouped = defaultdict(list)
    for row in rows:
        grouped[_scope(row)].append(row)
    for group in grouped.values():
        group.sort(key=lambda item: (item.get("fetched_at") or 0,
                                    sum(item[m] is not None for m in METRICS)), reverse=True)
        best = dict(group[0])
        for other in group[1:]:
            for field in METRICS:
                if best[field] is None and other[field] is not None:
                    best[field] = other[field]
                    best.setdefault("metric_sources", {})[field] = other.get("source_url")
        yield best


def import_warnings(read_diagnostics, wanted=None):
    """Summarize the latest attempts, never including unrelated player records."""
    if not read_diagnostics:
        return []
    snapshot = read_diagnostics()
    warnings = []
    for league in snapshot.get("sources", ()):
        sid = league["source_id"]
        if wanted is not None and sid not in wanted:
            continue
        failures = []

        def check(status, detail, at, stage):
            if status in {"request_error", "parse_error", "blocked", "unknown", "partial",
                          "empty_protocol", "empty_catalog"}:
                failures.append((at or 0, stage, status, detail or ""))

        check(league.get("catalog_status"), league.get("catalog_detail"),
              league.get("catalog_checked_at"), "список турниров")
        pending, unpublished = 0, 0
        for tour in league.get("tournaments", ()):
            check(tour.get("status"), tour.get("detail"), tour.get("checked_at"), "календарь")
            for match in tour.get("matches", ()):
                status = match.get("status")
                check(status, match.get("detail"), match.get("checked_at"), "протокол")
                pending += int(status == "pending")
                unpublished += int(status == "unpublished")
        if not failures and not pending and not unpublished:
            continue
        at, stage, status, detail = max(failures, key=lambda entry: entry[0], default=(None, "", "", ""))
        if not status:
            status = "pending" if pending else "unpublished"
        label = {"request_error": "сбой запроса к лиге", "blocked": "доступ ограничен",
                 "partial": "данные получены не полностью",
                 "empty_protocol": "в таблице протокола нет игроков", "empty_catalog": "в каталоге нет турниров",
                 "parse_error": "не распознан формат", "unknown": "причина не установлена",
                 "pending": "есть непроверенные матчи", "unpublished": "есть неопубликованные протоколы"}[status]
        reason = f"{stage}: {label}" if stage else label
        if detail and detail.casefold() != label:
            reason += f" ({detail[:160]})"
        warnings.append({"source_id": sid, "source_name": league.get("name") or sid,
                         "status": status, "reason": reason, "checked_at": at, "errors": len(failures),
                         "pending": pending, "unpublished": unpublished, "loaded": league.get("loaded", 0),
                         "last_protocol_success": league.get("last_protocol_success")})
    return warnings


def parse_joinsport_profile_rows(soup):
    """Read season/club rows only; site totals must not be counted a second time."""
    table = soup.select_one("table.table--player")
    if table is None:
        return []
    columns = {}
    aliases = {"и": "matches", "игры": "matches", "матчи": "matches",
               "г": "goals", "голы": "goals", "пас": "assists", "п": "assists",
               "передачи": "assists", "жк": "yellow_cards", "кк": "red_cards",
               "mvp": "mvp_count", "лм": "mvp_count"}
    for index, header in enumerate(table.select("tr.table__head th")):
        key = aliases.get(re.split(r"\s*\(", header.get_text(" ", strip=True).casefold())[0])
        if key:
            columns[key] = index
    if not {"matches", "goals"} & columns.keys():
        return []
    result, season, seen = [], None, set()
    for row in table.select("tr"):
        cells = row.find_all("td", recursive=False)
        classes = row.get("class", ())
        if not cells:
            continue
        if "table__head-total" in classes:
            text = cells[0].get_text(" ", strip=True)
            season = season_label(None, text) if re.fullmatch(r"(?:19|20)\d{2}(?:\s*[/–-]\s*(?:(?:19|20)\d{2}|\d{2}))?", text) else None
            continue
        if not season or "table__season-total" not in classes:
            continue
        link = cells[0].select_one('a[href*="/team/"]')
        if link is None:
            continue
        team = link.get_text(" ", strip=True)
        if not team:
            continue
        token = (season, urlparse(link["href"]).path)
        if token in seen:
            continue
        seen.add(token)
        stats = {}
        for field, i in columns.items():
            text = cells[i].get_text(" ", strip=True) if i < len(cells) else ""
            match = re.fullmatch(r"([0-9]{1,9})(?:\s*\([0-9]{1,9}\))?", text)
            stats[field] = int(match[1]) if match else None
        if any(value is not None for value in stats.values()):
            result.append({"team": team, "season": season, "career_stats": stats})
    return result


def read_career_summaries(accounts, sources):
    # Importing db initializes SQLite. Keep pure projections independent of disk.
    import db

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
        if "career_source_account" in account:
            # Projected card totals are never a second published summary.
            # Keep only the old, source-backed row for this exact identity.
            original = account.get("career_source_account")
            account = (original if isinstance(original, dict) and original.get("source_id") == source_id
                       and profile_id(original, source) == player_id
                       and original.get("verified") is not False and original.get("confirmed") is not False else {})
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
            if cached and isinstance(cached[0], dict):
                value, timestamp = cached
                profile = value.get("profile")
                rows = profile.get("career_rows") if isinstance(profile, dict) else None
                for row in rows or []:
                    if isinstance(row, dict):
                        preferred.append(_item(row, detail="summary" if row.get("tournament_id") else "club",
                                               official=True, fetched_at=timestamp, **options))

        if source_id in {"liga5x5", "ligastart"}:
            cached = db.get_source_snapshot(source_id, f"joinsport-profile-v1:{player_id}")
            if cached and isinstance(cached[0], list):
                for row in cached[0]:
                    if isinstance(row, dict):
                        preferred.append(_item(row, detail="club", fetched_at=cached[1], **options))

        # The selected account may contain source-backed club totals already
        # captured by the existing search. They are broad summaries, not
        # synthetic games; keep only the finest available slice per club.
        legacy_teams = [team for team in (account.get("teams") or []) if isinstance(team, dict)]
        # A live search result may have both explicit official stats and a
        # count of linked local protocols. Only skip protocol-derived totals.
        from_protocols = (account.get("imported_only") or account.get("protocol_url")
                          or account.get("career_contains_protocol_rows")
                          or (account.get("protocol_matches") and not account.get("career_stats")
                              and account.get("career_contains_protocol_rows") is not False))
        preferred = [row for row in preferred if any(row[m] is not None for m in METRICS)]
        active_clubs = defaultdict(list)
        for row in preferred:
            active_clubs[club_key(row["team"])].append(row)
        for team in legacy_teams:
            if team.get("protocol_url") or "protocols_partial" in team:
                continue
            row = _item(team, detail="summary" if team.get("tournament_id") else "club", **options)
            if from_protocols or not any(row[m] is not None for m in METRICS):
                continue
            existing = active_clubs[club_key(row["team"])]
            # A season from an old card can fill an unrelated gap. Do not
            # inject its broad club total on top of an already indexed season.
            if not existing or row.get("tournament_id") or (row["season"] and all(
                    other["season"] and season_key(other["season"]) != season_key(row["season"])
                    for other in existing)):
                preferred.append(row)

        if not preferred and not from_protocols:
            preferred.append(_item({**account, "team": None, "division": None, "tournament_name": None,
                                    "tournament_id": None}, detail="account", **options))
        # A bare account identifier isn't evidence of a season or a zero.
        output.extend(row for row in _preferred(preferred)
                      if any(row[metric] is not None for metric in METRICS))
    return output
