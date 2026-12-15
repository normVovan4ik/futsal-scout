"""Player career projections over the latest local match and summary revisions.

IDs are scoped to the publishing league. A canonical match link is only read
from the server-side match store, never from the browser or a name comparison.
"""
from collections import defaultdict
from datetime import datetime
import re
from urllib.parse import urljoin, urlsplit

from fastapi import HTTPException

from career_sources import club_key, format_label, import_warnings, season_key, season_label


METRICS = ("matches", "protocol_matches", "goals", "assists", "yellow_cards", "red_cards", "mvp_count")


def _text(value):
    return str(value).strip() if isinstance(value, (int, str)) and not isinstance(value, bool) else ""


def _source_url(value, config):
    """Only link to a configured publisher, including its equivalent IDNA host."""
    base = config.get("base_url")
    if not base or not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed, expected = urlsplit(urljoin(base, value.strip())), urlsplit(base)
        if (parsed.scheme not in ("https", "http") or parsed.username or parsed.password
                or parsed.port not in (None, 80, 443) or not parsed.hostname
                or not expected.hostname
                or parsed.hostname.removeprefix("www.").encode("idna") != expected.hostname.encode("idna")
                or "\\" in parsed.netloc):
            return None
    except (ValueError, UnicodeError):
        return None
    return parsed.geturl()


def _identity(row, source_id, config):
    if row.get("confirmed") is False or row.get("verified") is False:
        return None
    player_id = _text(row.get("account_id")) or _text(row.get("player_id"))
    if not player_id:
        url = _source_url(row.get("player_url"), config)
        if url:
            match = re.fullmatch(r"/(?:tournament\d+/)?players?/([^/]+)/?", urlsplit(url).path)
            if match:
                player_id = match[1]
    if player_id.isdecimal():
        player_id = player_id.lstrip("0")
    return (source_id, player_id) if player_id else None


def _accepted(accounts, sources):
    accepted = {}
    for account in accounts:
        if not isinstance(account, dict):
            continue
        source_id = _text(account.get("source_id"))
        if source_id not in sources:
            continue
        key = _identity(account, source_id, sources[source_id])
        if key and key not in accepted:
            accepted[key] = {**account, "player_id": key[1],
                             "player_url": _source_url(account.get("player_url"), sources[source_id])}
    return accepted


def _format(value):
    text = _text(value)
    return format_label(text) or text or None


def _number(row, key):
    if row.get(key + "_known") is False:
        return None
    value = row.get(key)
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"\d{1,9}", value.strip()):
        return int(value)
    return None


def _item(data, player, person, account, config, detail):
    source_id, player_id = person
    tournament = _text(data.get("tournament_name") or data.get("division"))
    season = season_label(_text(data.get("season")), tournament)
    fmt = _format(data.get("format")) or format_label(None, tournament)
    values = {key: _number(player, key) for key in METRICS}
    if detail == "match":
        for field, flag in (("matches", "played"), ("protocol_matches", "in_protocol")):
            # Being listed in a protocol is not evidence of time on court.
            value = player.get(flag)
            values[field] = int(value) if isinstance(value, bool) else None

    url = (_source_url(data.get("protocol_url") or data.get("source_url"), config)
           or _source_url(player.get("player_url"), config) or account["player_url"])
    if not url and player_id.isdecimal():
        url = _source_url("/player/" + player_id, config)
    return {
        "source_id": source_id, "source_name": config.get("name", source_id),
        "source_url": url, "player_id": player_id,
        "team": _text(player.get("team") or player.get("team_name")) or None,
        "tournament_id": _text(data.get("tournament_id")) or None,
        "tournament_name": tournament or None, "season": season, "format": fmt,
        "detail": detail, "values": values, "excluded": set(), "references": [],
        "_metric_sources": {k: _source_url(v, config) for k, v in data["metric_sources"].items()}
                           if detail != "match" and isinstance(data.get("metric_sources"), dict) else {},
    }


def _same_scope(row, narrower):
    if row["detail"] == "account":
        return True
    if row["team"] and narrower["team"] and club_key(row["team"]) != club_key(narrower["team"]):
        return False
    if row["detail"] == "club":
        # An annual club summary must not suppress another season or format.
        if row["format"] and narrower["format"] and row["format"] != narrower["format"]:
            return False
        return (not row["season"] or not narrower["season"]
                or season_key(row["season"]) == season_key(narrower["season"]))
    if row["tournament_id"] and narrower["tournament_id"]:
        return row["tournament_id"] == narrower["tournament_id"]
    return (row["tournament_name"] == narrower["tournament_name"]
            and season_key(row["season"]) == season_key(narrower["season"])
            and row["format"] == narrower["format"])


def _evidence(accounts, matches, summaries, sources):
    """Prefer protocols over overlapping rollups, one metric at a time."""
    scoped = defaultdict(list)
    for match in matches:
        src = _text(match.get("source_id"))
        tid, mid = _text(match.get("tournament_id")), _text(match.get("match_id"))
        if src not in sources or not tid or not mid:
            continue
        for player in match.get("players") or ():
            person = _identity(player, src, sources[src])
            member = _text(player.get("public_profile_id"))
            if member.isdecimal() and (src, member) in accounts:
                person = (src, member)
            if person not in accounts:
                continue
            item = _item(match, player, person, accounts[person], sources[src], "match")
            item.update(match_id=mid, canonical_match_id=_text(match.get("canonical_match_id")) or None,
                        date=_text(match.get("date")) or None,
                        home_team=_text(match.get("home_team")), away_team=_text(match.get("away_team")),
                        home_score=_number(match, "home_score"), away_score=_number(match, "away_score"),
                        updated_at=match.get("updated_at") or match.get("last_success") or match.get("fetched_at"),
                        stale=bool(match.get("stale")), import_status=match.get("import_status"))
            scoped[person].append(item)

    # Store summaries only for the exact account; never join another namesake.
    seen = set()
    levels = {"summary": 1, "club": 2, "account": 3}
    for summary in sorted(summaries, key=lambda r: levels.get(r.get("detail"), 1)):
        src = _text(summary.get("source_id"))
        person = _identity(summary, src, sources.get(src, {}))
        if person not in accounts:
            continue
        detail = summary.get("detail", "summary")
        if detail not in levels:
            continue
        item = _item(summary, summary, person, accounts[person], sources[src], detail)
        key = (person, club_key(item["team"]), item["tournament_id"] or item["tournament_name"],
               season_key(item["season"]), item["format"], detail)
        if key in seen:
            continue
        seen.add(key)
        overlaps = [row for row in scoped[person]
                    if levels.get(row["detail"], 0) < levels[detail] and _same_scope(item, row)]
        item["_covered"] = {_provider_key(r) for r in overlaps if r["detail"] == "match"}
        for field in METRICS:
            if any(row["values"][field] is not None and field not in row["excluded"] for row in overlaps):
                item["excluded"].add(field)
            elif item["values"][field] is not None:
                for row in overlaps:
                    row["excluded"].add(field)
        scoped[person].append(item)
    return [item for rows in scoped.values() for item in rows]


def _provider_key(row):
    return row["source_id"], row["tournament_id"], row["match_id"]


def _priority(row):
    stamp = row.get("updated_at")
    try:
        epoch = float(stamp)
    except (ValueError, TypeError):
        try:
            epoch = datetime.fromisoformat(str(stamp)).timestamp()
        except (ValueError, OverflowError, OSError):
            epoch = 0
    return epoch, sum(v is not None for v in row["values"].values())


def _deduplicate(items):
    """A second provider may fill a missing stat but cannot add another game."""
    played = [row for row in items if row["detail"] == "match"]
    rollups = [row for row in items if row["detail"] != "match"]
    canonical = {}
    for row in played:
        if row["canonical_match_id"]:
            canonical.setdefault(_provider_key(row), ("canonical", row["canonical_match_id"]))

    unique, duplicates = {}, 0
    covered = defaultdict(set)
    for item in played + rollups:
        if item["detail"] == "match":
            local = _provider_key(item)
            key = canonical.get(local, local)
            for field in METRICS:
                if item["values"][field] is not None:
                    covered[field].add(key)
        else:
            key = ("summary", len(unique))
            # Mirrored games with no per-player appearance flag may be covered
            # by two published totals. Never add both, or assume the remaining
            # contribution is zero. Retain the second rollup as context.
            keys = {canonical.get(k, k) for k in item.pop("_covered")}
            for field in METRICS:
                if item["values"][field] is None or field in item["excluded"]:
                    continue
                if covered[field] & keys:
                    item["excluded"].add(field)
                else:
                    covered[field].update(keys)
        reference = {k: item[k] for k in ("source_id", "source_name", "source_url")}
        reference["fields"] = [f for f in METRICS if item["values"][f] is not None and f not in item["excluded"]]
        sources_by_field = item.pop("_metric_sources")
        if key not in unique:
            # A newer summary can omit one stat still available in another
            # official table. Attribute the fallback to that actual page.
            by_url = {item["source_url"]: reference}
            for field in reference["fields"][:]:
                url = sources_by_field.get(field)
                if url and url != item["source_url"]:
                    reference["fields"].remove(field)
                    by_url.setdefault(url, {**reference, "source_url": url, "fields": []})["fields"].append(field)
            item["references"].extend(by_url.values())
            unique[key] = item
            continue
        duplicates += 1
        chosen = unique[key]
        reference["fields"] = [f for f in reference["fields"] if chosen["values"][f] is None]
        for field in reference["fields"]:
            chosen["values"][field] = item["values"][field]
            chosen["excluded"].discard(field)
        chosen["references"].append(reference)
    return list(unique.values()), duplicates


def _stats(rows):
    totals, partial = {}, []
    for key in METRICS:
        relevant = [r["values"][key] for r in rows if key not in r["excluded"]]
        values = [v for v in relevant if v is not None]
        totals[key] = sum(values) if values else None
        if values and (len(values) < len(relevant) or any(
                r["detail"] != "match" and key in r["excluded"] and r["values"][key] is not None
                for r in rows)):
            partial.append(key)
    return {"totals": totals, "partial": partial}


def build_career(accounts, matches, summaries, *, sources, season=None, source_id=None, game_format=None):
    accepted = _accepted(accounts, sources)
    evidence = _evidence(accepted, matches, summaries, sources)

    def choices(field, reverse=False):
        values = {r[field] for r in evidence}
        if field == "season":
            # Show one filter for equivalent short/long season spellings.
            aliases = {season_key(v): v for v in sorted(values - {None}, key=lambda value: (len(value), value))}
            values = set(aliases.values()) | ({None} if None in values else set())
        ordered = sorted(values - {None}, reverse=reverse)
        return ordered + ([None] if None in values else [])

    options = {"seasons": choices("season", True), "formats": choices("format"),
               "sources": [{"id": src, "name": sources[src].get("name", src)} for src in choices("source_id")]}
    filters = {"season": _text(season), "source_id": _text(source_id), "format": _format(game_format)}
    # Filter first, so a duplicate can still be inspected in either provider.
    selected = [r for r in evidence if all(
        not v or (r[k] or "__unknown__") == v or (k == "season" and season_key(r[k]) == season_key(v))
        for k, v in filters.items())]

    selected.sort(key=_priority, reverse=True)
    items, duplicates = _deduplicate(selected)
    items.sort(key=lambda r: (r["season"] or "", r.get("date") or ""), reverse=True)
    timeline = defaultdict(list)
    for index, row in enumerate(items):
        row["excluded"] = sorted(row["excluded"])
        group = (season_key(row["season"]), club_key(row["team"]), row["format"], row["source_id"],
                 row["tournament_id"] or row["tournament_name"], row["detail"] in ("account", "club"))
        timeline[group].append(index)
    groups = [{**{k: items[idx[0]][k] for k in ("season", "format", "team", "tournament_name",
                                                "tournament_id", "source_id", "source_name")},
               "indices": idx, **_stats([items[i] for i in idx])} for idx in timeline.values()]
    return {**_stats(items), "items": items, "groups": groups, "options": options,
            "duplicates": duplicates, "account_count": len(accepted)}


def register(app, *, read_matches, read_summaries, sources, read_diagnostics=None, refresh_profiles=None):
    @app.post("/api/career")
    def career(payload: dict):
        submitted = payload.get("accounts")
        if not isinstance(submitted, list) or len(submitted) > 100:
            raise HTTPException(400, "Укажите список аккаунтов игрока")
        accounts = list(_accepted(submitted, sources).values())
        if not accounts:
            raise HTTPException(400, "В карточке нет подтверждённого аккаунта лиги")
        profile_status = (refresh_profiles(accounts)
                          if refresh_profiles and payload.get("refresh_profile") is True else None)
        # Read through on every request, including an unfiltered refresh. A
        # changed goalscorer therefore updates both careers, without rescans.
        result = build_career(accounts, read_matches(), read_summaries(accounts), sources=sources,
                              source_id=payload.get("source_id"), season=payload.get("season"),
                              game_format=payload.get("format"))
        wanted = {account["source_id"] for account in accounts}
        if payload.get("source_id"):
            wanted.intersection_update([_text(payload["source_id"])])
        result["import_warnings"] = import_warnings(read_diagnostics, wanted)
        if profile_status is not None:
            result["profile_status"] = profile_status
        return result
