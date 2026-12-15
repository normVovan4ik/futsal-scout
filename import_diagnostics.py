"""Local import health and auditable, idempotent protocol replacement.

Initial reads work against pre-feature databases. The first observed calendar
or checked protocol creates only the import tables below. No fixture data is
inserted into the user's store. All external requests are user-triggered.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import re
import time
from contextlib import closing, contextmanager
from threading import Lock
from urllib.parse import parse_qs, urlsplit

from fastapi import Body, HTTPException, Request

import db
from import_adapters import (BASE, NAGRADION, STATS, catalog, details, field_id, league_url,
                             parse_calendar, parse_protocol, local_path, supplemental_events_url, merge_events)

logger = logging.getLogger(__name__)
DEFAULTS = {
    "liga5x5": [("1067438", "Зал I · 1 дивизион"), ("1067442", "Зал I · 2 дивизион"),
                ("1067661", "Лига 5×5 · 14/15")],
    "ligastart": [("1067411", "Лига Старт · Футзал 26/27"), ("1067514", "Лига Старт · Футзал, дети")],
}
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS import_calendars (
        source_id TEXT NOT NULL, tournament_id TEXT NOT NULL, title TEXT NOT NULL,
        calendar TEXT, checked_at REAL NOT NULL, success_at REAL, status TEXT NOT NULL, detail TEXT,
        PRIMARY KEY (source_id,tournament_id))""",
    """CREATE TABLE IF NOT EXISTS import_protocols (
        source_id TEXT NOT NULL, tournament_id TEXT NOT NULL, match_id TEXT NOT NULL,
        protocol TEXT, checked_at REAL NOT NULL, success_at REAL, status TEXT NOT NULL, detail TEXT,
        PRIMARY KEY (source_id,tournament_id,match_id))""",
    """CREATE TABLE IF NOT EXISTS import_changes (
        id INTEGER PRIMARY KEY, source_id TEXT NOT NULL, tournament_id TEXT NOT NULL,
        match_id TEXT NOT NULL, changed_at REAL NOT NULL, changes TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS import_progress (
        source_id TEXT NOT NULL, tournament_id TEXT NOT NULL, revision REAL NOT NULL,
        next_offset INTEGER, future INTEGER, PRIMARY KEY(source_id,tournament_id))""",
)
LABELS = {"ok": "Загружено", "unknown": "Причина неизвестна", "unpublished": "Протокол не опубликован",
          "request_error": "Ошибка запроса", "parse_error": "Ошибка разбора", "pending": "Не проверено",
          "partial": "Загружено частично", "empty": "Нет завершённых матчей",
          "empty_catalog": "В каталоге нет турниров", "empty_protocol": "В таблице протокола нет игроков",
          "ignored": "Есть более свежая проверка"}
MATCH_FIELDS = ("tournament_name", "season", "format", "date", "home_team", "away_team",
                "home_score", "away_score", "canonical_match_id")
PLAYER_FIELDS = ("name", "team", "played", "in_protocol", *STATS)
BATCH = 24
_active_lock = Lock()
_active = set()


class ImportBusy(RuntimeError):
    """Another manual request is already fetching this tournament."""


def _dump(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _load(text, default=None):
    try:
        return json.loads(text) if text else default
    except (ValueError, TypeError):
        return default


@contextmanager
def _transaction():
    with closing(db.get_db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        for statement in SCHEMA:
            conn.execute(statement)
        yield conn


def _exists(conn, table="import_calendars"):
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone())


def _accept_attempt(conn, key, success, last, at, revision, background_since, cursor):
    """Check request age and advance the durable cursor in the same transaction as its result."""
    sid, tid, _mid = key
    if background_since is not None:
        # A background pass can still be fetching earlier fixtures when the
        # user corrects this one. It must not resurrect the pre-correction data.
        with _active_lock:
            if (db.DB_PATH, sid, tid) in _active:
                return False
        fresh = conn.execute("""SELECT 1 FROM import_calendars WHERE source_id=? AND tournament_id=?
                                AND checked_at>?""", (sid, tid, background_since)).fetchone()
        if fresh:
            return False
        at = min(at, background_since)
    if revision is not None:
        if cursor is not None:
            start, end = cursor
            updated = conn.execute("""UPDATE import_progress SET next_offset=?
                WHERE source_id=? AND tournament_id=? AND revision=? AND next_offset=?""",
                                   (end, sid, tid, revision, start))
            if updated.rowcount != 1:
                return False
        else:
            row = conn.execute("SELECT revision FROM import_progress WHERE source_id=? AND tournament_id=?",
                               (sid, tid)).fetchone()
            if not row or row[0] != revision:
                return False
    # A skipped stale result may still complete this position in the current
    # calendar. A new calendar cannot be advanced by an older caller.
    return max(last or 0, success or 0) <= at


def _source(source):
    if not isinstance(source, str) or source not in BASE:
        raise ValueError("Неизвестная лига")
    return source


def _number(n):
    if isinstance(n, bool) or not re.fullmatch(r"[0-9]{1,9}", str(n)):
        return None
    return int(n)


def _player(source, raw):
    pid = raw.get("player_id") or raw.get("account_id")
    profile = raw.get("player_url")
    if not pid and profile:
        match = re.fullmatch(r"(?:/tournament\d+)?/player/(\d+)", local_path(source, profile))
        pid = match[1] if match else None
    if not pid:
        raise ValueError("У игрока в протоколе нет идентификатора")
    pid = field_id(pid)
    member = raw.get("public_profile_id")
    member = field_id(member) if source in NAGRADION and _number(member) else None
    out = {"player_id": pid, "player_url": BASE[source] + "/player/" + (member or pid),
           "name": raw.get("name") or None, "team": raw.get("team") or raw.get("team_name") or None}
    if member:
        out["public_profile_id"] = member
    for key in STATS:
        value = _number(raw.get(key))
        if raw.get(key + "_known") is False and not value:
            value = None
        out[key] = value
    out["in_protocol"] = raw.get("in_protocol", True)
    out["played"] = raw.get("played")
    if "played" not in raw and raw.get("matches_known") is True and _number(raw.get("matches")) in (0, 1):
        out["played"] = bool(int(raw["matches"]))
    for field in ("in_protocol", "played"):
        if not isinstance(out[field], bool):
            out[field] = None
    return out


def _match(source, tid, mid, data):
    record = {key: data.get(key) for key in MATCH_FIELDS}
    for key, value in details(record.get("tournament_name")).items():
        record[key] = record.get(key) or value
    record.update(source_id=source, tournament_id=tid, match_id=mid, protocol_url=league_url(source, tid, mid))
    for field in ("home_score", "away_score"):
        record[field] = _number(record.get(field))
    return record


def _normalize(data):
    source = _source(data["source_id"])
    tid, mid = field_id(data["tournament_id"]), field_id(data["match_id"])
    normalized = _match(source, tid, mid, data)
    people = {}
    for p in data.get("players") or []:
        player = _player(source, p)
        key = player["player_id"]
        if key in people and people[key] != player:
            raise ValueError("Один ID игрока с различными результатами в протоколе")
        people[key] = player
    if not people:
        raise ValueError("Не найдены игроки в протоколе")
    normalized["players"] = [people[k] for k in sorted(people)]
    return normalized


def _changes(old, new):
    diff = []
    for key in MATCH_FIELDS:
        if old.get(key) != new.get(key):
            diff.append({"field": key, "before": old.get(key), "after": new.get(key)})
    before, after = ({r["player_id"]: r for r in version["players"]} for version in (old, new))
    for pid in sorted(before.keys() | after.keys()):
        a, b = before.get(pid, {}), after.get(pid, {})
        who = {"player_id": pid, "name": b.get("name") or a.get("name")}
        for key in PLAYER_FIELDS:
            if a.get(key) != b.get(key):
                diff.append({**who, "field": key, "before": a.get(key), "after": b.get(key)})
    return diff


def _legacy(source, tid, mid, rows, title=None):
    if not rows or not isinstance(rows, list):
        return None
    try:
        return _normalize(dict(source_id=source, tournament_id=tid, match_id=mid, players=rows,
                               tournament_name=title))
    except (TypeError, ValueError, AttributeError, KeyError):
        return None


def _old_match(conn, source, tid, mid):
    found = conn.execute("SELECT * FROM import_protocols WHERE source_id=? AND tournament_id=? AND match_id=?",
                         (source, tid, mid)).fetchone()
    if found and found["protocol"]:
        return _load(found["protocol"]), found["success_at"], found["checked_at"]
    snap = conn.execute("SELECT payload,fetched_at FROM source_snapshots WHERE namespace=? AND snapshot_key=?",
                        (f"{source}:protocols:{tid}", f"/tournament{tid}/match/{mid}")).fetchone()
    legacy = _legacy(source, tid, mid, _load(snap["payload"])) if snap else None
    return legacy, snap["fetched_at"] if legacy else None, found["checked_at"] if found else None


def _upsert_snapshot(conn, namespace, key, data, at):
    conn.execute("""INSERT INTO source_snapshots(namespace,snapshot_key,payload,fetched_at) VALUES(?,?,?,?)
        ON CONFLICT(namespace,snapshot_key) DO UPDATE SET payload=excluded.payload, fetched_at=excluded.fetched_at""",
                 (namespace, key, _dump(data), at))


def _sync_nagradion(conn, row, at):
    """Update the legacy, protocol-derived index; never overwrite official aggregate-only rows."""
    sid, tid, mid = (row[k] for k in ("source_id", "tournament_id", "match_id"))
    if sid not in NAGRADION:
        return
    namespace, path = f"{sid}:protocols:{tid}", f"/tournament{tid}/match/{mid}"
    players = []
    for p in row["players"]:
        players.append({**p, "player_id": int(p["player_id"]), "matches": int(p["played"] is True),
                        "matches_known": p["played"] is not None, "protocol_matches": int(p["in_protocol"] is True),
                        **{k + "_known": p[k] is not None for k in STATS},
                        **{k: p[k] or 0 for k in STATS}})
    _upsert_snapshot(conn, namespace, path, players, at)
    _rebuild_nagradion_rollup(conn, sid, tid, row["tournament_name"], at)


def _rebuild_nagradion_rollup(conn, sid, tid, title, at):
    namespace = f"{sid}:protocols:{tid}"
    index = sid + ":tournaments:v1"
    prior = conn.execute("SELECT payload FROM source_snapshots WHERE namespace=? AND snapshot_key=?",
                         (index, tid)).fetchone()
    previous = _load(prior["payload"], []) if prior else []
    if any(not player.get("protocol_url") for player in previous):
        return None, False
    calendar = conn.execute("SELECT calendar FROM import_calendars WHERE source_id=? AND tournament_id=?",
                            (sid, tid)).fetchone()
    expected = _load(calendar["calendar"]) if calendar else None
    records = {key: _load(payload, []) for key, payload in conn.execute(
        "SELECT snapshot_key,payload FROM source_snapshots WHERE namespace=?", (namespace,))}
    total, cols = {}, ("matches", "protocol_matches", *STATS)
    aliases = {}
    for rows in records.values():
        for p in rows:
            member = p.get("public_profile_id")
            if member:
                aliases.setdefault(str(p["player_id"]), set()).add(str(member))
    partial = expected is None or any(f"/tournament{tid}/match/{i}" not in records for i in expected)
    for route, rows in records.items():
        if expected is not None and route.rsplit("/", 1)[-1] not in expected:
            continue
        for p in rows:
            known = aliases.get(str(p["player_id"]), ())
            member = p.get("public_profile_id") or (next(iter(known)) if len(known) == 1 else p["player_id"])
            key = (str(member), p.get("team"))
            player = total.setdefault(key, dict(
                name=p.get("name"), player_id=int(member), team=p.get("team"), tournament_id=tid,
                division=title, player_url=BASE[sid] + "/player/" + key[0],
                protocol_url=BASE[sid] + route, protocols_partial=partial, matches_known=True,
                **dict.fromkeys((k + "_known" for k in STATS), True), **dict.fromkeys(cols, 0)))
            for k in cols:
                player[k] += _number(p.get(k)) or 0
            player["matches_known"] &= bool(p.get("matches_known"))
            for k in STATS:
                player[k + "_known"] &= bool(p.get(k + "_known", k != "assists" and p.get(k) is not None))
    rows = list(total.values())
    if rows:
        _upsert_snapshot(conn, index, tid, rows, at)
    return (rows if rows or not partial else None), not partial


def refresh_nagradion_rollup(source_id, tournament_id, title, *, background_since=None):
    with _transaction() as conn:
        if background_since is not None:
            # Only use the latest accepted calendar title, never the older
            # job's title, even if its last HTTP request completed most recently.
            current = conn.execute("""SELECT title FROM import_calendars
                WHERE source_id=? AND tournament_id=? AND checked_at>=?""",
                                   (source_id, tournament_id, background_since)).fetchone()
            if current:
                title = current[0]
        return _rebuild_nagradion_rollup(conn, source_id, tournament_id, title, time.time())


def _incomplete(old, new):
    """Do not treat disappearing fields/rosters as a confirmed correction."""
    previous = {p["player_id"]: p for p in old["players"]}
    missing = {p["player_id"] for p in old["players"] if p["in_protocol"] is not False}
    missing.difference_update(p["player_id"] for p in new["players"])
    if missing:
        return "Неполный состав: отсутствуют игроки из сохранённого протокола"
    for key in ("home_score", "away_score"):
        if old.get(key) is not None and new.get(key) is None:
            return "Нет ранее опубликованного счёта"
    for player in new["players"]:
        before = previous.get(player["player_id"])
        if not before:
            continue
        if any(before.get(k) is not None and player.get(k) is None for k in STATS):
            return "Не все ранее известные показатели игроков опубликованы"
        # Participation inferred from an event may legitimately become
        # unknown when a scorer is corrected. Do not infer a bench appearance.
        if (before.get("played") is not None and player.get("played") is None
                and not before.get("goals") and not before.get("assists")):
            return "Нет ранее опубликованных данных об участии игрока"
        if before.get("in_protocol") is not None and player.get("in_protocol") is None:
            return "Не указан состав из предыдущего протокола"
    return None


def _retain_metadata(old, new):
    # A roster-only refresh may omit independent identity links and metadata.
    for key in ("canonical_match_id", "date", "format", "season", "home_team", "away_team", "tournament_name"):
        if old.get(key) and not new.get(key):
            new[key] = old[key]
    previous = {p["player_id"]: p for p in old["players"]}
    for player in new["players"]:
        before = previous.get(player["player_id"], {})
        for key in ("name", "team"):
            if before.get(key) and not player.get(key):
                player[key] = before[key]
        if before.get("public_profile_id") and not player.get("public_profile_id"):
            player.update(public_profile_id=before["public_profile_id"], player_url=before["player_url"])


def save_protocol(match, *, now=None, revision=None, warning=None, background_since=None, _cursor=None):
    """Replace exactly one successful protocol, recording corrections in the same transaction."""
    at = time.time() if now is None else now
    new = _normalize(match)
    key = tuple(new[k] for k in ("source_id", "tournament_id", "match_id"))
    with _transaction() as conn:
        old, success, last = _old_match(conn, *key)
        if not _accept_attempt(conn, key, success, last, at, revision, background_since, _cursor):
            return {"changed": False, "ignored": True, "changes": []}
        if old:
            _retain_metadata(old, new)
            reason = warning or _incomplete(old, new)
            if reason:
                # Insert too: the last good data can live only in a legacy snapshot.
                _record_failure(conn, key, old, success, at, "partial", reason)
                return {"changed": False, "changes": [], "kept": True, "detail": reason}
        diff = _changes(old, new) if old else []
        conn.execute("""INSERT INTO import_protocols VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(source_id,tournament_id,match_id) DO UPDATE SET protocol=excluded.protocol,
            status=excluded.status, detail=excluded.detail, checked_at=excluded.checked_at,
            success_at=excluded.success_at""",
                     (*key, _dump(new), at, at, "partial" if warning else "ok", warning))
        if diff:
            conn.execute("""INSERT INTO import_changes(source_id,tournament_id,match_id,changed_at,changes)
                         VALUES(?,?,?,?,?)""", (*key, at, _dump(diff)))
        _sync_nagradion(conn, new, at)
    return {"changed": not old or bool(diff), "changes": diff, "created": old is None}


def _record_failure(conn, key, old, success, at, status, detail):
    conn.execute("""INSERT INTO import_protocols VALUES(?,?,?,?,?,?,?,?)
        ON CONFLICT(source_id,tournament_id,match_id) DO UPDATE SET status=excluded.status,
        detail=excluded.detail, checked_at=excluded.checked_at""",
                 (*key, _dump(old) if old else None, at, success, status, detail))


def _failed(source, tid, mid, status, detail, *, now=None, revision=None, background_since=None, _cursor=None):
    at = time.time() if now is None else now
    with _transaction() as conn:
        key = source, tid, mid
        old, success, last = _old_match(conn, *key)
        if not _accept_attempt(conn, key, success, last, at, revision, background_since, _cursor):
            return False
        _record_failure(conn, key, old, success, at, status, detail)
        return True


def _calendar(source, tid, title, games, status, message, at, *, manual=False, future=None, background=False):
    """Accept only a current calendar. Persist its cursor with the same transaction."""
    with _transaction() as conn:
        key = (source, tid)
        prior = conn.execute("SELECT * FROM import_calendars WHERE source_id=? AND tournament_id=?", key).fetchone()
        if prior and prior["checked_at"] > at:
            return False
        old = _load(prior["calendar"]) if prior else None
        existing = conn.execute("SELECT * FROM import_progress WHERE source_id=? AND tournament_id=?",
                                key).fetchone()
        pending = existing and existing["next_offset"] is not None
        if background:
            with _active_lock:
                if (db.DB_PATH, source, tid) in _active:
                    return False
            if pending:
                if games is None or (old or {}).keys() != games.keys():
                    return False
                title = prior["title"]
        if status == "partial" and old:
            # A failed round must not erase matches belonging to the other round.
            games = {**old, **games}
        conn.execute("""INSERT INTO import_calendars VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(source_id,tournament_id) DO UPDATE SET
            title=CASE WHEN excluded.calendar IS NOT NULL THEN excluded.title ELSE title END,
            calendar=coalesce(excluded.calendar,calendar),success_at=coalesce(excluded.success_at,success_at),
            checked_at=excluded.checked_at,status=excluded.status,detail=excluded.detail""",
                     (*key, title, _dump(games) if games is not None else None,
                      at, at if status == "ok" else None, status, message))
        if games is not None:
            # An overlapping background refresh of the same fixtures must not
            # rewind an in-flight manual pass. A changed list invalidates its offsets.
            if not manual and pending and (old or {}).keys() == games.keys():
                conn.execute("UPDATE import_progress SET future=? WHERE source_id=? AND tournament_id=?",
                             (future, *key))
            else:
                conn.execute("""INSERT INTO import_progress VALUES(?,?,?,?,?)
                    ON CONFLICT(source_id,tournament_id) DO UPDATE SET
                    revision=excluded.revision,next_offset=excluded.next_offset,future=excluded.future""",
                             (*key, at, 0 if manual and games else None, future))
        return True


def record_calendar(source_id, tournament_id, tournament_name, matches, *, now=None,
                    manual=False, future=None, warning=None, background=False):
    sid, tid = _source(source_id), field_id(tournament_id)
    records = {}
    for item in matches:
        mid = field_id(item["match_id"])
        data = {**item, "tournament_name": tournament_name}
        records[mid] = _match(sid, tid, mid, data)
    if _calendar(sid, tid, tournament_name, records, "partial" if warning else "ok", warning,
                 time.time() if now is None else now, manual=manual, future=future, background=background):
        return records
    return None


def _blocked(status):
    return bool(status.get("blocked") or status.get("status_code") in {401, 403, 429, 468})


def _status(status):
    if not status or not any(status.get(k) for k in ("status_code", "error", "blocked")):
        return "unknown", "Причину не удалось установить"
    code = status.get("status_code")
    detail = f"HTTP {code}" if code else (status.get("error") or "Нет ответа источника")
    if _blocked(status):
        detail += " · доступ ограничен источником"
    return "request_error", detail


def _extra_rounds(source, tid, meta, fetch):
    """Read only bounded, same-tournament round links supplied by the public calendar."""
    base = league_url(source, tid)
    rows, future, warnings, blocked = [], 0, [], False
    seen = set()
    for url in meta.get("round_urls", []):
        parts = urlsplit(url)
        query = parse_qs(parts.query, keep_blank_values=True)
        if (url.partition("?")[0] != base or parts.fragment or set(query) - {"round_id", "type"}
                or query.get("type", ["dates"]) != ["dates"] or len(query.get("round_id", [])) != 1
                or not re.fullmatch(r"[0-9]{1,16}", query["round_id"][0])):
            warnings.append("Неизвестная ссылка на этап календаря")
            continue
        rid = query["round_id"][0]
        if rid in seen:
            continue
        if len(seen) >= 8:
            warnings.append("Проверены не все этапы большого календаря")
            break
        seen.add(rid)
        page, status = _get(fetch, url)
        if page is None:
            warnings.append(f"Этап {rid}: {_status(status)[1]}")
            if _blocked(status):
                blocked = True
                break
            continue
        extra = {}
        try:
            matches = parse_calendar(source, tid, page, meta=extra)
        except (ValueError, TypeError, KeyError, AttributeError, IndexError):
            matches = None
        if matches is None:
            warnings.append(f"Этап {rid}: календарь не распознан")
        else:
            rows.extend(matches)
            future += extra.get("future", 0)
    return rows, future, "; ".join(warnings[:3]) or None, blocked


def observe_calendar(source_id, tournament_id, name, page, status, *, now=None, fetch=None, outcome=None):
    sid, tid = _source(source_id), field_id(tournament_id)
    at = time.time() if now is None else now
    output = outcome if outcome is not None else {}
    if page is None:
        reason, message = _status(status)
    else:
        try:
            meta = {}
            matches = parse_calendar(sid, tid, page, meta=meta)
            if matches is not None:
                future = meta.get("future", 0)
                warning = None
                if fetch and meta.get("round_urls"):
                    extra, upcoming, warning, blocked = _extra_rounds(sid, tid, meta, fetch)
                    matches = [*matches, *extra]
                    future += upcoming
                    output["blocked"] = blocked
                games = record_calendar(sid, tid, name, matches, now=at, manual=fetch is not None,
                                        future=future, warning=warning, background=fetch is None)
                if games is None:
                    output.update(status="ignored", detail=LABELS["ignored"])
                else:
                    output.update(status="partial" if warning else "ok", detail=warning)
                return games
        except (ValueError, TypeError, KeyError, AttributeError, IndexError):
            logger.warning("Calendar mismatch: %s/%s", sid, tid)
        reason, message = "parse_error", "Структура календаря не распознана"
    if not _calendar(sid, tid, name, None, reason, message, at, background=fetch is None):
        reason, message = "ignored", LABELS["ignored"]
    output.update(status=reason, detail=message, blocked=_blocked(status))
    return None


def _calendar_record(source, tid, mid):
    with closing(db.get_db()) as conn:
        if not _exists(conn):
            return {}
        result = conn.execute("SELECT calendar FROM import_calendars WHERE source_id=? AND tournament_id=?",
                              (source, tid)).fetchone()
        return _load(result["calendar"], {}).get(mid, {}) if result else {}


def _supplement(source, tid, mid, protocol, current, fetch):
    """An optional event tab can establish extra goals, never invalidate a roster."""
    warning = "Не удалось подтвердить все голы на вкладке «События»"
    try:
        url = supplemental_events_url(source, tid, mid, protocol, current)
        if not url:
            return current, None, False
        if url != BASE[source] + f"/match/{mid}?active=events":
            return current, warning, False
        page, status = _get(fetch, url)
        if page is None:
            return current, f"{warning}: {_status(status)[1]}", _blocked(status)
        merged = merge_events(source, current, page)
        if merged:
            return merged, None, False
    except (ValueError, TypeError, KeyError, AttributeError, IndexError):
        logger.warning("Match events mismatch: %s/%s/%s", source, tid, mid)
    return current, warning, False


def _reconcile_sparse_goals(match):
    """JoinSport omits icons for a zero. Only infer it after the side's score is accounted for."""
    teams = match.get("home_team"), match.get("away_team")
    if not all(teams) or teams[0] == teams[1]:
        return
    for side, team in zip(("home", "away"), teams):
        score = _number(match.get(side + "_score"))
        players = [p for p in match["players"] if p.get("team") == team]
        if score is None or sum(_number(p.get("goals")) or 0 for p in players) != score:
            continue
        for player in players:
            # Explicit None (e.g. missing column in a table) stays unknown.
            player.setdefault("goals", 0)


def observe_protocol(source_id, tournament_id, name, path, protocol, match_status, *,
                     now=None, revision=None, fetch=None, background_since=None, _cursor=None):
    source, tid = _source(source_id), field_id(tournament_id)
    mid = field_id(urlsplit(str(path)).path.rstrip("/").split("/")[-1])
    at = time.time() if now is None else now
    if protocol is None:
        reason, message = _status(match_status)
    else:
        try:
            data = parse_protocol(source, protocol, match_id=mid, tournament_id=tid)
            if data and not data.get("unpublished") and not data.get("empty"):
                previous = _calendar_record(source, tid, mid)
                current = {**previous, **{k: v for k, v in data.items() if v is not None},
                           "source_id": source, "tournament_id": tid,
                           "tournament_name": previous.get("tournament_name") or name, "match_id": mid}
                warning, blocked = None, False
                if fetch is not None and source not in NAGRADION:
                    current, warning, blocked = _supplement(source, tid, mid, protocol, current, fetch)
                if source not in NAGRADION and not warning:
                    _reconcile_sparse_goals(current)
                saved = save_protocol(current, now=at, revision=revision, warning=warning,
                                      background_since=background_since, _cursor=None if blocked else _cursor)
                latest = "ignored" if saved.get("ignored") else "partial" if warning or saved.get("kept") else "ok"
                return {"status": latest, "detail": warning, "blocked": blocked, **saved}
            if data and data.get("empty"):
                reason, message = "empty_protocol", LABELS["empty_protocol"]
            elif data:
                reason, message = "unpublished", "Источник указал, что протокола пока нет"
            else:
                reason, message = "parse_error", "Не распознаны данные протокола"
        except (ValueError, TypeError, KeyError, AttributeError, IndexError):
            reason, message = "parse_error", "Некорректная структура протокола"
    if not _failed(source, tid, mid, reason, message, now=at, revision=revision,
                   background_since=background_since, _cursor=None if _blocked(match_status) else _cursor):
        return {"status": "ignored", "changed": False, "ignored": True, "detail": LABELS["ignored"]}
    return {"status": reason, "changed": False, "detail": message}


def _state(*, include_history=False, seeds=None):
    """Overlay health metadata on legacy snapshots without migrating or mutating on reads."""
    matches, tournaments, history, cached = {}, {}, [], {}
    def tournament(sid, tid, name=None):
        key = sid, str(tid)
        entry = tournaments.setdefault(key, {"source_id": sid, "tournament_id": key[1],
                                             "tournament_name": name or f"Турнир {tid}", "status": "pending",
                                             "checked_at": None, "success_at": None, "detail": None,
                                             "summary_at": None, "summary_rows": None, "calendar": None,
                                             "revision": None, "next": None, "future": None})
        if name:
            entry["tournament_name"] = name
        return entry

    for sid, pairs in {**DEFAULTS, **(seeds or {})}.items():
        if sid in BASE:
            for tid, name in pairs:
                tournament(sid, field_id(tid), name)
    with closing(db.get_db()) as conn:
        conn.execute("BEGIN")
        legacy = conn.execute("""SELECT namespace,snapshot_key,payload,fetched_at FROM source_snapshots
           WHERE namespace LIKE '%:protocols:%' OR namespace LIKE '%:tournaments:v1'
           OR snapshot_key IN ('catalog-v2','catalog-v3','import-catalog','import-catalog-status') ORDER BY fetched_at""")
        for namespace, key, raw, at in legacy:
            sid, _, group = namespace.partition(":")
            if sid not in BASE:
                continue
            if not group:
                if key == "import-catalog-status":
                    latest = _load(raw, {})
                    cached.setdefault(sid, {}).update(catalog_status=latest.get("status"),
                                                      catalog_detail=latest.get("detail"), catalog_checked_at=at)
                    continue
                if key == "import-catalog":
                    cached.setdefault(sid, {}).update(catalog_success_at=at)
                for pair in _load(raw, []) or []:
                    if isinstance(pair, (list, tuple)) and len(pair) == 2 and str(pair[0]).isdigit():
                        tournament(sid, field_id(pair[0]), pair[1])
            elif group == "tournaments:v1" and key.isdigit():
                rows = _load(raw, [])
                name = next((r["division"] for r in rows if isinstance(r, dict) and r.get("division")), None)
                tournament(sid, key, name).update(summary_at=at, summary_rows=len(rows))
            elif group.startswith("protocols:"):
                tid = group.partition(":")[2]
                parts = re.fullmatch(rf"/tournament{re.escape(tid)}/match/(\d+)", key)
                if not parts or not tid.isdigit():
                    continue
                mid = parts[1]
                title = tournament(sid, tid)["tournament_name"]
                data = _legacy(sid, tid, mid, _load(raw), title)
                if data:
                    matches[sid, tid, mid] = {"protocol": data, "status": "ok", "checked_at": at,
                                              "success_at": at, "detail": None}
        if include_history:
            for sid, count, at in conn.execute("""SELECT namespace,COUNT(*),MAX(fetched_at)
                      FROM source_snapshots WHERE snapshot_key LIKE 'search:%' GROUP BY namespace"""):
                cached.setdefault(sid, {}).update(queries=count, search_at=at)
        if _exists(conn):
            for row in conn.execute("SELECT * FROM import_calendars"):
                tour = tournament(row["source_id"], row["tournament_id"], row["title"])
                tour.update(calendar=_load(row["calendar"]), **{k: row[k] for k in ("status", "detail", "checked_at", "success_at")})
            if _exists(conn, "import_progress"):
                for row in conn.execute("SELECT * FROM import_progress"):
                    tour = tournament(row["source_id"], row["tournament_id"])
                    tour.update(revision=row["revision"], next=row["next_offset"], future=row["future"])
            for row in conn.execute("SELECT * FROM import_protocols"):
                key = (row["source_id"], row["tournament_id"], row["match_id"])
                data = _load(row["protocol"])
                if not data and key in matches:
                    data = matches[key]["protocol"]
                if key[:2] not in tournaments:
                    tournament(*key[:2], (data or {}).get("tournament_name"))
                matches[key] = {"protocol": data, **{k: row[k] for k in ("status", "detail", "checked_at", "success_at")}}
            if include_history:
                for row in conn.execute("SELECT * FROM import_changes ORDER BY id DESC LIMIT 200"):
                    history.append({**dict(row), "changes": _load(row["changes"], [])})
    return tournaments, matches, history, cached


def _stale(state):
    return bool(state.get("protocol") and state.get("status") != "ok"
                and state.get("success_at") != state.get("checked_at"))


def read_matches():
    """Current last-good snapshots only. A failed refresh never drops a player from history."""
    tournaments, states, _, _ = _state()
    result = []
    for (sid, tid, mid), state in states.items():
        if not state.get("protocol"):
            continue
        tournament = tournaments[sid, tid]
        data = state["protocol"]
        fixture = (tournament.get("calendar") or {}).get(mid, {})
        for key in MATCH_FIELDS:
            if data.get(key) is None:
                data[key] = fixture.get(key)
        if not data.get("tournament_name") or data["tournament_name"] == f"Турнир {tid}":
            data["tournament_name"] = tournament["tournament_name"]
        for key, value in details(data["tournament_name"]).items():
            data[key] = data.get(key) or value
        data.update(last_success=state["success_at"], stale=_stale(state), import_status=state["status"])
        result.append(data)
    # Backfill the public link in views of older snapshots only when a newer
    # protocol proves the alias on the same provider. Never match by name.
    aliases = {}
    for match in result:
        if match["source_id"] not in NAGRADION:
            continue
        for person in match["players"]:
            if person.get("public_profile_id"):
                aliases.setdefault((match["source_id"], person["player_id"]), set()).add(person["public_profile_id"])
    if aliases:
        for match in result:
            sid = match["source_id"]
            for person in match["players"]:
                known = aliases.get((sid, person["player_id"]), ())
                if not person.get("public_profile_id") and len(known) == 1:
                    member = next(iter(known))
                    person.update(public_profile_id=member, player_url=BASE[sid] + "/player/" + member)
    # Readers that collapse confirmed mirrors must see the newest accepted
    # revision first, irrespective of insertion order in the underlying DB.
    result.sort(key=lambda row: row.get("last_success") or 0, reverse=True)
    return result


def diagnostics(*, sources=None, seeds=None):
    tournaments, states, history, search = _state(include_history=True, seeds=seeds)
    leagues = {sid: {"source_id": sid, "name": (sources or {}).get(sid, {}).get("name", sid),
                     "tournaments": [], "source_url": league_url(sid),
                     "catalog_status": "pending", "catalog_checked_at": None, "catalog_success_at": None,
                     "catalog_detail": None, **search.get(sid, {})}
               for sid in BASE}
    by_tour = {}
    for sid, tid, mid in states:
        by_tour.setdefault((sid, tid), set()).add(mid)
    for (sid, tid), tour in tournaments.items():
        calendar = tour.pop("calendar")
        known = set(calendar or {})
        loaded, expected = 0, len(known) if calendar is not None else None
        rows = []
        for mid in known | by_tour.get((sid, tid), set()):
            state = states.get((sid, tid, mid), {})
            data = state.get("protocol")
            info = (calendar or {}).get(mid, {})
            in_calendar = mid in known if calendar is not None else None
            loaded += int(bool(data) and in_calendar is not False)
            status = state.get("status", "pending")
            row = {k: (data or {}).get(k) if (data or {}).get(k) is not None else info.get(k)
                   for k in ("home_team", "away_team", "home_score", "away_score", "date")}
            rows.append({**row, "match_id": mid, "in_calendar": in_calendar, "loaded": bool(data),
                         "status": status, "stale": _stale(state), "detail": state.get("detail"),
                         "last_success": state.get("success_at"),
                         "checked_at": state.get("checked_at"), "protocol_url": league_url(sid, tid, mid),
                         "players": len(data["players"]) if data else None})
        rows.sort(key=lambda row: (row["date"] or "", row["match_id"]), reverse=True)
        last_ok = max([r["last_success"] or 0 for r in rows] + [tour["summary_at"] or 0, tour["success_at"] or 0])
        protocol_at = max((r["last_success"] or 0 for r in rows if r["loaded"]), default=0)
        tour.update(completed=expected, loaded=loaded, last_success=last_ok or None,
                    last_protocol_success=protocol_at or None,
                    need_attention=sum(r["status"] != "ok" for r in rows),
                    stale=sum(r["stale"] for r in rows),
                    matches=rows, calendar_url=league_url(sid, tid))
        leagues[sid]["tournaments"].append(tour)
    for league in leagues.values():
        tours = league["tournaments"]
        tours.sort(key=lambda t: (-(t["last_success"] or t["checked_at"] or 0), t["tournament_name"].casefold()))
        league["loaded"] = sum(t["loaded"] for t in tours)
        league["last_protocol_success"] = max((t["last_protocol_success"] or 0 for t in tours), default=0) or None
        league["need_attention"] = sum(t["need_attention"] + int(t["status"] not in ("ok", "pending")) for t in tours)
        league["need_attention"] += int(league["catalog_status"] not in ("ok", "pending"))
        league["last_success"] = max([t["last_success"] or 0 for t in tours] + [league.get("search_at") or 0]) or None
    return {"sources": list(leagues.values()), "history": history, "labels": LABELS}


def _get(fetch, url):
    try:
        page, status = fetch(url)
        if (not status.get("ok", page is not None) or _blocked(status)
                or not 200 <= (status.get("status_code") or 200) < 300):
            return None, status
        return page, status
    except TimeoutError:
        return None, {"ok": False, "error": "Источник не ответил вовремя"}
    except OSError:
        return None, {"ok": False, "error": "Не удалось подключиться"}


def discover(sid, fetch):
    sid = _source(sid)
    at = time.time()
    page, status = _get(fetch, league_url(sid))
    pairs = {}
    if page is None:
        reason, message = _status(status)
    else:
        meta = {}
        try:
            pairs = {field_id(tid): name for tid, name in catalog(sid, page, meta=meta).items()}
        except (ValueError, TypeError, KeyError, AttributeError, IndexError):
            logger.warning("Catalog mismatch: %s", sid)
        if pairs:
            reason, message = "ok", None
        elif meta.get("empty"):
            reason, message = "empty_catalog", LABELS["empty_catalog"]
        else:
            reason, message = "parse_error", "Не удалось распознать список турниров"
    result = {"status": reason, "detail": message, "count": len(pairs), "blocked": _blocked(status)}
    with _transaction() as conn:
        latest = conn.execute("""SELECT MAX(fetched_at) FROM source_snapshots WHERE namespace=?
            AND snapshot_key IN ('import-catalog-status','import-catalog')""", (sid,)).fetchone()[0]
        if latest and latest > at:
            return {"status": "ignored", "detail": LABELS["ignored"], "count": 0}
        _upsert_snapshot(conn, sid, "import-catalog-status", result, at)
        if pairs:
            prior = conn.execute("SELECT payload FROM source_snapshots WHERE namespace=? AND snapshot_key='import-catalog'",
                                 (sid,)).fetchone()
            combined = dict(_load(prior[0], [])) if prior else {}
            combined.update(pairs)
            _upsert_snapshot(conn, sid, "import-catalog", list(combined.items()), at)
    return result


def _snapshot(sid, tid):
    """Read one calendar and the protocol keys, not every player's history for each batch."""
    with closing(db.get_db()) as conn:
        conn.execute("BEGIN")
        saved, known, loaded = {}, set(), set()
        if _exists(conn):
            row = conn.execute("SELECT * FROM import_calendars WHERE source_id=? AND tournament_id=?",
                               (sid, tid)).fetchone()
            if row:
                saved.update(calendar=_load(row["calendar"]), tournament_name=row["title"],
                             status=row["status"], detail=row["detail"])
            if _exists(conn, "import_progress"):
                progress = conn.execute("SELECT * FROM import_progress WHERE source_id=? AND tournament_id=?",
                                        (sid, tid)).fetchone()
                if progress:
                    saved.update(next=progress["next_offset"], revision=progress["revision"], future=progress["future"])
            for mid, present in conn.execute("""SELECT match_id,protocol IS NOT NULL FROM import_protocols
                                              WHERE source_id=? AND tournament_id=?""", (sid, tid)):
                known.add(mid)
                if present:
                    loaded.add(mid)
        # Pre-diagnostics releases only indexed protocol rows in source_snapshots.
        if sid in NAGRADION:
            for key, payload in conn.execute("SELECT snapshot_key,payload FROM source_snapshots WHERE namespace=?",
                                             (f"{sid}:protocols:{tid}",)):
                route = re.fullmatch(rf"/tournament{tid}/match/(\d+)", key)
                if route and route[1] not in loaded and _legacy(sid, tid, route[1], _load(payload)):
                    loaded.add(route[1])
                    known.add(route[1])
        if not saved.get("tournament_name"):
            for raw, in conn.execute("""SELECT payload FROM source_snapshots WHERE namespace=?
                   AND snapshot_key IN ('catalog-v2','catalog-v3','import-catalog') ORDER BY fetched_at DESC""", (sid,)):
                name = next((pair[1] for pair in _load(raw, []) if isinstance(pair, list)
                             and len(pair) == 2 and str(pair[0]) == tid), None)
                if name:
                    saved["tournament_name"] = name
                    break
    if saved.get("calendar") is not None:
        loaded.intersection_update(saved["calendar"])
    return saved, known, len(loaded)


def recheck(source_id, tournament_id, fetch, *, match_id=None, title=None,
            offset=0, revision=None, restart=False, batch_size=None):
    """Check one bounded batch; the database, not the browser, owns the resume token."""
    sid, tid = _source(source_id), field_id(tournament_id)
    key = (db.DB_PATH, sid, tid)
    with _active_lock:
        if key in _active:
            raise ImportBusy("Этот турнир уже проверяется. Обновите экран после загрузки.")
        _active.add(key)
    try:
        return _run_batch(sid, tid, fetch, match_id, title, offset, revision, restart, batch_size)
    finally:
        with _active_lock:
            _active.discard(key)


def _run_batch(sid, tid, fetch, match_id, title, offset, revision, restart, batch_size):
    size = BATCH if batch_size is None else batch_size
    if (type(offset) is not int or offset < 0 or type(size) is not int or not 1 <= size <= BATCH
            or type(restart) is not bool or (restart and (offset or revision is not None))
            or (match_id is not None and (offset or revision is not None or restart))):
        raise ValueError("Неверная позиция в календаре или размер пачки")
    saved, known, loaded = _snapshot(sid, tid)
    title = title or saved.get("tournament_name") or dict(DEFAULTS.get(sid, ())).get(tid) or f"Турнир {tid}"
    result = dict(checked=0, changed=0, failures=0, warnings=0, saved=0, ignored=0, loaded=loaded, blocked=False,
                  next=None, revision=None, calendar_loaded=False, calendar_status=saved.get("status", "pending"),
                  total=len(saved.get("calendar") or {}), calendar_total=len(saved.get("calendar") or {}),
                  offset=0, processed=0, future=saved.get("future"),
                  resumed=False, detail=None)
    if match_id is not None:
        mid = field_id(match_id)
        if mid not in (saved.get("calendar") or {}) and mid not in known:
            raise ValueError("Матч отсутствует в календаре и сохранённых протоколах")
        mids = [mid]
    elif not restart and (offset or revision is not None or saved.get("next") is not None):
        if not offset and revision is None:
            offset, revision = saved["next"], saved["revision"]
            result["resumed"] = True
        if (revision is None or revision != saved.get("revision") or offset != saved.get("next")
                or saved.get("calendar") is None):
            raise ValueError("Календарь или прогресс изменился. Обновите экран и продолжите импорт.")
        mids = sorted(saved["calendar"], key=int)
    else:
        revision = time.time()
        page, status = _get(fetch, league_url(sid, tid))
        if page is not None and title == f"Турнир {tid}":
            heading = page.select_one("h1,h2")
            if heading:
                title = heading.get_text(" ", strip=True)[:240] or title
        outcome = {}
        games = observe_calendar(sid, tid, title, page, status, now=revision, fetch=fetch, outcome=outcome)
        result.update(calendar_status=outcome["status"], detail=outcome.get("detail"),
                      blocked=bool(outcome.get("blocked")))
        if games is None:
            return {**result, "status": outcome["status"]}
        # Partial calendars retain previously known matches from unavailable divisions.
        saved, _, loaded = _snapshot(sid, tid)
        if saved.get("revision") != revision:
            return {**result, "status": "ignored", "detail": LABELS["ignored"], "loaded": loaded}
        mids = sorted(saved["calendar"], key=int)
        result.update(calendar_loaded=True, future=saved.get("future"), loaded=loaded)
    result.update(total=len(mids), calendar_total=len(saved.get("calendar") or {}),
                  offset=offset, revision=revision, processed=offset)
    if result["blocked"]:
        return {**result, "status": "request_error"}
    if not mids:
        if result["calendar_status"] == "partial":
            return {**result, "status": "partial"}
        return {**result, "status": "empty", "detail": (
            "В календаре есть матчи, но ни у одного нет подтверждённого результата" if result["future"] else "В календаре нет завершённых матчей")}

    # Sequential dispatch is deliberate: never start another request after a restriction.
    errors = []
    for index, mid in enumerate(mids[offset:offset + size], start=offset):
        at = time.time()
        page, status = _get(fetch, league_url(sid, tid, mid))
        cursor = (index, index + 1 if index + 1 < len(mids) else None) if match_id is None else None
        item = observe_protocol(sid, tid, title, mid, page, status, now=at, revision=revision,
                                fetch=fetch, _cursor=cursor)
        result["checked"] += 1
        result["changed"] += int(item["changed"])
        result["saved"] += int(item["status"] in ("ok", "partial") and not item.get("kept"))
        result["ignored"] += int(item.get("ignored", False))
        if item["status"] == "partial":
            result["warnings"] += 1
            result["detail"] = result["detail"] or item["detail"]
        elif item["status"] not in ("ok", "ignored"):
            errors.append(item)
        if _blocked(status) or item.get("blocked"):
            result.update(blocked=True, detail=item.get("detail") or _status(status)[1])
            break
        result["processed"] += 1
        if item.get("ignored") and revision is not None:
            current, _, _ = _snapshot(sid, tid)
            if current.get("revision") != revision or current.get("next") != cursor[1]:
                break

    result["failures"] = len(errors)
    current, _, result["loaded"] = _snapshot(sid, tid)
    cursor = result["processed"] if result["processed"] < len(mids) else None
    if match_id is None:
        if current.get("revision") != revision or current.get("next") != cursor:
            return {**result, "status": "ignored", "detail": LABELS["ignored"]}
        # A restriction ends this pass. Only a subsequent explicit action retries this ID.
        if not result["blocked"]:
            result["next"] = cursor
    if result["blocked"]:
        result["status"] = "request_error"
    elif errors:
        kinds = {item["status"] for item in errors}
        result["status"] = "partial" if result["saved"] or len(kinds) > 1 else errors[0]["status"]
        result["detail"] = result["detail"] or errors[0]["detail"]
    elif result["warnings"]:
        result["status"] = "partial"
    elif not result["saved"]:
        result.update(status="ignored", detail=LABELS["ignored"])
    elif match_id is None and saved.get("status") != "ok":
        result.update(status="partial", detail=saved.get("detail"))
    else:
        result["status"] = "ok"
    return result


def _local(request):
    host = request.client.host if request.client else ""
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host in {"localhost", "testclient"}
    name = request.url.hostname
    origin = request.headers.get("origin")
    if not loopback or name not in ("localhost", "127.0.0.1", "::1", "testserver"):
        raise HTTPException(403, "Экран доступен только на этом компьютере")
    if origin and origin != f"{request.url.scheme}://{request.url.netloc}":
        raise HTTPException(403, "Недопустимый источник запроса")


def register(app, *, sources, fetch, seeds=None):
    @app.get("/api/imports")
    def import_state(request: Request):
        _local(request)
        return diagnostics(sources=sources, seeds=seeds)

    @app.post("/api/imports/recheck")
    def import_retry(request: Request, payload: dict = Body(...)):
        _local(request)
        try:
            sid = _source(payload.get("source_id"))
            if payload.get("catalog") is True:
                return discover(sid, fetch)
            tid = field_id(payload.get("tournament_id"))
            options = dict((seeds or {}).get(sid, ()))
            return recheck(sid, tid, fetch, match_id=payload.get("match_id"), title=options.get(tid),
                           offset=payload.get("offset", 0), revision=payload.get("revision"),
                           restart=payload.get("restart", False), batch_size=payload.get("batch_size"))
        except ImportBusy as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
