"""Local import health and auditable, idempotent protocol replacement.

Initial reads work against pre-feature databases. The first observed calendar
or checked protocol creates only the three tables below. No fixture data is
inserted into the user's store. All external requests are user-triggered.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import re
import time
from contextlib import closing, contextmanager
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

from fastapi import Body, HTTPException, Request

import db
from import_adapters import (BASE, NAGRADION, STATS, catalog, details, field_id, league_url,
                             parse_calendar, parse_protocol, local_path)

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
)
LABELS = {"ok": "Загружено", "unknown": "Причина неизвестна", "unpublished": "Протокол не опубликован",
          "request_error": "Ошибка запроса", "parse_error": "Ошибка разбора", "pending": "Не проверено"}
MATCH_FIELDS = ("tournament_name", "season", "format", "date", "home_team", "away_team",
                "home_score", "away_score", "canonical_match_id")
PLAYER_FIELDS = ("name", "team", "played", "in_protocol", *STATS)
BATCH = 24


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


def _exists(conn):
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='import_calendars'").fetchone())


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
    out = {"player_id": pid, "player_url": BASE[source] + "/player/" + pid,
           "name": raw.get("name") or None, "team": raw.get("team") or raw.get("team_name") or None}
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
                        "assists_known": p["assists"] is not None,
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
    partial = expected is None or any(f"/tournament{tid}/match/{i}" not in records for i in expected)
    for route, rows in records.items():
        if expected is not None and route.rsplit("/", 1)[-1] not in expected:
            continue
        for p in rows:
            key = (str(p["player_id"]), p.get("team"))
            player = total.setdefault(key, dict(
                name=p.get("name"), player_id=p["player_id"], team=p.get("team"), tournament_id=tid,
                division=title, player_url=BASE[sid] + "/player/" + key[0],
                protocol_url=BASE[sid] + route, protocols_partial=partial, matches_known=True,
                assists_known=True, **dict.fromkeys(cols, 0)))
            for k in cols:
                player[k] += _number(p.get(k)) or 0
            player["matches_known"] &= bool(p.get("matches_known"))
            player["assists_known"] &= bool(p.get("assists_known"))
    rows = list(total.values())
    if rows:
        _upsert_snapshot(conn, index, tid, rows, at)
    return (rows if rows or not partial else None), not partial


def refresh_nagradion_rollup(source_id, tournament_id, title):
    with _transaction() as conn:
        return _rebuild_nagradion_rollup(conn, source_id, tournament_id, title, time.time())


def save_protocol(match, *, now=None):
    """Replace exactly one successful protocol, recording corrections in the same transaction."""
    at = time.time() if now is None else now
    new = _normalize(match)
    key = tuple(new[k] for k in ("source_id", "tournament_id", "match_id"))
    with _transaction() as conn:
        old, success, last = _old_match(conn, *key)
        if max(last or 0, success or 0) > at:
            return {"changed": False, "ignored": True, "changes": []}
        # A source may not echo our independently confirmed equivalence link.
        if old and old.get("canonical_match_id") and not new.get("canonical_match_id"):
            new["canonical_match_id"] = old["canonical_match_id"]
        diff = _changes(old, new) if old else []
        conn.execute("""INSERT INTO import_protocols VALUES(?,?,?,?,?,?,'ok',NULL)
            ON CONFLICT(source_id,tournament_id,match_id) DO UPDATE SET protocol=excluded.protocol,
            status='ok', detail=NULL, checked_at=excluded.checked_at, success_at=excluded.success_at""",
                     (*key, _dump(new), at, at))
        if diff:
            conn.execute("""INSERT INTO import_changes(source_id,tournament_id,match_id,changed_at,changes)
                         VALUES(?,?,?,?,?)""", (*key, at, _dump(diff)))
        _sync_nagradion(conn, new, at)
    return {"changed": not old or bool(diff), "changes": diff, "created": old is None}


def _failed(source, tid, mid, status, detail, *, now=None):
    at = time.time() if now is None else now
    with _transaction() as conn:
        old, success, last = _old_match(conn, source, tid, mid)
        if max(last or 0, success or 0) > at:
            return
        conn.execute("""INSERT INTO import_protocols VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(source_id,tournament_id,match_id) DO UPDATE SET status=excluded.status,
            detail=excluded.detail, checked_at=excluded.checked_at""",
                     (source, tid, mid, _dump(old) if old else None, at, success, status, detail))


def _calendar(source, tid, title, games, status, message, at):
    with _transaction() as conn:
        conn.execute("""INSERT INTO import_calendars VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(source_id,tournament_id) DO UPDATE SET
            title=CASE WHEN excluded.calendar IS NOT NULL THEN excluded.title ELSE title END,
            calendar=coalesce(excluded.calendar,calendar),success_at=coalesce(excluded.success_at,success_at),
            checked_at=excluded.checked_at,status=excluded.status,detail=excluded.detail
            WHERE excluded.checked_at>=checked_at""",
                     (source, tid, title, _dump(games) if games is not None else None,
                      at, at if games is not None else None, status, message))


def record_calendar(source_id, tournament_id, tournament_name, matches, *, now=None):
    sid, tid = _source(source_id), field_id(tournament_id)
    records = {}
    for item in matches:
        mid = field_id(item["match_id"])
        data = {**item, "tournament_name": tournament_name}
        records[mid] = _match(sid, tid, mid, data)
    _calendar(sid, tid, tournament_name, records, "ok", None, time.time() if now is None else now)
    return records


def _status(status):
    if not status or not any(status.get(k) for k in ("status_code", "error", "blocked")):
        return "unknown", "Причину не удалось установить"
    code = status.get("status_code")
    detail = f"HTTP {code}" if code else "Нет ответа источника"
    if status.get("blocked"):
        detail += " · доступ ограничен источником"
    return "request_error", detail


def observe_calendar(source_id, tournament_id, name, page, status, *, now=None):
    sid, tid = _source(source_id), field_id(tournament_id)
    at = time.time() if now is None else now
    if page is None:
        reason, message = _status(status)
    else:
        try:
            matches = parse_calendar(sid, tid, page)
            if matches is not None:
                return record_calendar(sid, tid, name, matches, now=at)
        except (ValueError, TypeError, KeyError, AttributeError, IndexError):
            logger.warning("Calendar mismatch: %s/%s", sid, tid)
        reason, message = "parse_error", "Структура календаря не распознана"
    _calendar(sid, tid, name, None, reason, message, at)
    return None


def _calendar_record(source, tid, mid):
    with closing(db.get_db()) as conn:
        if not _exists(conn):
            return {}
        result = conn.execute("SELECT calendar FROM import_calendars WHERE source_id=? AND tournament_id=?",
                              (source, tid)).fetchone()
        return _load(result["calendar"], {}).get(mid, {}) if result else {}


def observe_protocol(source_id, tournament_id, name, path, protocol, match_status, *, now=None):
    source, tid, mid = _source(source_id), field_id(tournament_id), field_id(str(path).rstrip("/").split("/")[-1])
    at = time.time() if now is None else now
    if protocol is None:
        reason, message = _status(match_status)
    else:
        try:
            data = parse_protocol(source, protocol)
            if data and not data.get("unpublished"):
                previous = _calendar_record(source, tid, mid)
                current = {**previous, **{k: v for k, v in data.items() if v is not None},
                           "source_id": source, "tournament_id": tid, "tournament_name": name, "match_id": mid}
                saved = save_protocol(current, now=at)
                return {"status": "ok", **saved}
            if data:
                reason, message = "unpublished", "Источник указал, что протокола пока нет"
            else:
                reason, message = "parse_error", "Не распознаны данные протокола"
        except (ValueError, TypeError, KeyError, AttributeError, IndexError):
            reason, message = "parse_error", "Некорректная структура протокола"
    _failed(source, tid, mid, reason, message, now=at)
    return {"status": reason, "changed": False}


def _state(*, include_history=False, seeds=None):
    """Overlay health metadata on legacy snapshots without migrating or mutating on reads."""
    matches, tournaments, history, cached = {}, {}, [], {}
    def tournament(sid, tid, name=None):
        key = sid, str(tid)
        entry = tournaments.setdefault(key, {"source_id": sid, "tournament_id": key[1],
                                             "tournament_name": name or f"Турнир {tid}", "status": "pending",
                                             "checked_at": None, "success_at": None, "detail": None,
                                             "summary_at": None, "summary_rows": None, "calendar": None})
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
           OR snapshot_key IN ('catalog-v2','catalog-v3','import-catalog') ORDER BY fetched_at""")
        for namespace, key, raw, at in legacy:
            sid, _, group = namespace.partition(":")
            if sid not in BASE:
                continue
            if not group:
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
                cached[sid] = {"queries": count, "search_at": at}
        if _exists(conn):
            for row in conn.execute("SELECT * FROM import_calendars"):
                tour = tournament(row["source_id"], row["tournament_id"], row["title"])
                tour.update(calendar=_load(row["calendar"]), **{k: row[k] for k in ("status", "detail", "checked_at", "success_at")})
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
        data.update(last_success=state["success_at"], stale=state["status"] != "ok", import_status=state["status"])
        result.append(data)
    return result


def diagnostics(*, sources=None, seeds=None):
    tournaments, states, history, search = _state(include_history=True, seeds=seeds)
    leagues = {sid: {"source_id": sid, "name": (sources or {}).get(sid, {}).get("name", sid),
                     "tournaments": [], "source_url": league_url(sid), **search.get(sid, {})}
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
            status = state.get("status", "unknown")
            row = {k: (data or {}).get(k) if (data or {}).get(k) is not None else info.get(k)
                   for k in ("home_team", "away_team", "home_score", "away_score", "date")}
            rows.append({**row, "match_id": mid, "in_calendar": in_calendar, "loaded": bool(data),
                         "status": status, "detail": state.get("detail"), "last_success": state.get("success_at"),
                         "checked_at": state.get("checked_at"), "protocol_url": league_url(sid, tid, mid),
                         "players": len(data["players"]) if data else None})
        rows.sort(key=lambda row: (row["date"] or "", row["match_id"]), reverse=True)
        last_ok = max([r["last_success"] or 0 for r in rows] + [tour["summary_at"] or 0, tour["success_at"] or 0])
        tour.update(completed=expected, loaded=loaded, last_success=last_ok or None,
                    need_attention=sum(r["status"] != "ok" for r in rows),
                    stale=sum(r["loaded"] and r["status"] != "ok" for r in rows),
                    matches=rows, calendar_url=league_url(sid, tid))
        leagues[sid]["tournaments"].append(tour)
    for league in leagues.values():
        tours = league["tournaments"]
        tours.sort(key=lambda t: (-(t["last_success"] or t["checked_at"] or 0), t["tournament_name"].casefold()))
        league["loaded"] = sum(t["loaded"] for t in tours)
        league["need_attention"] = sum(t["need_attention"] + int(t["status"] not in ("ok", "pending")) for t in tours)
        league["last_success"] = max([t["last_success"] or 0 for t in tours] + [league.get("search_at") or 0]) or None
    return {"sources": list(leagues.values()), "history": history, "labels": LABELS}


def _get(fetch, url):
    try:
        page, status = fetch(url)
        if not status.get("ok", page is not None) or status.get("blocked") or not 200 <= (status.get("status_code") or 200) < 300:
            return None, status
        return page, status
    except (OSError, TimeoutError, ConnectionError):
        return None, {"ok": False, "error": "Не удалось подключиться"}


def discover(sid, fetch):
    sid = _source(sid)
    page, status = _get(fetch, league_url(sid))
    if page is None:
        return {"status": "request_error", "detail": _status(status)[1]}
    pairs = catalog(sid, page)
    if not pairs:
        return {"status": "parse_error", "detail": "Не удалось распознать список турниров"}
    with _transaction() as conn:
        prior = conn.execute("SELECT payload FROM source_snapshots WHERE namespace=? AND snapshot_key='import-catalog'",
                             (sid,)).fetchone()
        combined = dict(_load(prior[0], [])) if prior else {}
        combined.update(pairs)
        _upsert_snapshot(conn, sid, "import-catalog", list(combined.items()), time.time())
    return {"status": "ok", "count": len(pairs)}


def recheck(source_id, tournament_id, fetch, *, match_id=None, title=None, offset=0, revision=None):
    sid, tid = _source(source_id), field_id(tournament_id)
    if not isinstance(offset, int) or offset < 0 or offset % BATCH:
        raise ValueError("Неверная позиция в календаре")
    tournaments, states, _, _ = _state()
    saved = tournaments.get((sid, tid), {})
    title = title or saved.get("tournament_name") or f"Турнир {tid}"
    if match_id is not None:
        mid = field_id(match_id)
        if mid not in (saved.get("calendar") or {}) and (sid, tid, mid) not in states:
            raise ValueError("Матч отсутствует в календаре и сохранённых протоколах")
        mids = [mid]
    elif offset:
        if revision is None or revision != saved.get("success_at") or saved.get("calendar") is None:
            raise ValueError("Календарь изменился. Перепроверьте турнир заново.")
        mids = sorted(saved["calendar"], key=int)
    else:
        revision = time.time()
        page, status = _get(fetch, league_url(sid, tid))
        if page is not None and title == f"Турнир {tid}":
            heading = page.select_one("h1,h2")
            if heading:
                title = heading.get_text(" ", strip=True)[:240] or title
        games = observe_calendar(sid, tid, title, page, status, now=revision)
        if games is None:
            return {"status": "request_error" if page is None else "parse_error", "checked": 0,
                    "changed": 0, "detail": _status(status)[1] if page is None else "Календарь не распознан"}
        mids = sorted(games, key=int)

    def refresh(mid):
        at = time.time()
        page, status = _get(fetch, league_url(sid, tid, mid))
        return observe_protocol(sid, tid, title, mid, page, status, now=at)

    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="manual-import") as pool:
        results = list(pool.map(refresh, mids[offset:offset + BATCH]))
    end = offset + len(results)
    return {"status": "ok", "checked": len(results), "changed": sum(bool(r["changed"]) for r in results),
            "failures": sum(r["status"] != "ok" for r in results), "revision": revision,
            "total": len(mids), "next": end if end < len(mids) else None}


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
                           offset=payload.get("offset", 0), revision=payload.get("revision"))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
