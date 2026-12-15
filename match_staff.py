"""Read-only opponent dossier. All facts come from the last good match snapshots."""
from datetime import date, datetime
import re

from fastapi import HTTPException, Query

from career_sources import format_label, import_warnings


def _label(value):
    return " ".join(str(value or "").split())


def _key(value):
    # Don't turn similar club names, ages, divisions or reserve teams into one.
    return _label(value).casefold()


def _five(match):
    return format_label(match.get("format")) == "5×5"


def _date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    part = _label(value).split("T")[0].split(" ")[0]
    for pattern in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(part, pattern).date()
        except ValueError:
            pass
    return None


def _count(value):
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"\d{1,6}", value):
        return int(value)
    return None


def _team_names(match):
    return [_label(match.get(f"{side}_team")) for side in ("home", "away")]


def _sides_and_rosters(match):
    # The old Nagradion cache has identified rosters but no score-side mapping.
    # They can supply player facts, never the direction of a goal differential.
    sides = _team_names(match)
    names = {_key(name): name for name in sides if name}
    if not all(sides):
        for player in match.get("players") or ():
            name = _label(player.get("team"))
            if name:
                names.setdefault(_key(name), name)
    return names


def available_opponents(matches, sources):
    result = {}
    for match in matches:
        if not _five(match):
            continue
        source_id = match.get("source_id")
        if source_id not in sources:
            continue
        for team in _sides_and_rosters(match).values():
            if team:
                item = result.setdefault((source_id, _key(team)), {
                    "team": team, "source_id": source_id,
                    "source_name": sources[source_id].get("name") or source_id,
                    "tournaments": {},
                })
                tid = _label(match.get("tournament_id"))
                if tid:
                    item["tournaments"].setdefault(tid, _label(match.get("tournament_name")) or "Турнир")
    for item in result.values():
        item["tournaments"] = [{"id": tid, "name": name}
                               for tid, name in sorted(item["tournaments"].items())]
    return [item for _, item in sorted(result.items(), key=lambda pair: pair[0][::-1])]


def build_dossier(matches, team, *, source_id=None, since=None, until=None, tournament_id=None):
    """Aggregate by source and exact team name. No synthetic match or appearance."""
    start, end = _date(since), _date(until)
    if (since and not start) or (until and not end) or (start and end and start > end):
        raise ValueError("Проверьте границы периода")
    if not _key(team):
        raise ValueError("Укажите соперника")

    lines = []
    players = {}
    seen = set()
    unknown_dates = 0
    unknown_names = 0
    unknown_rosters = 0
    stale = 0
    scored, conceded = 0, 0
    wins, draws, losses = 0, 0, 0
    # Linked fixtures may arrive in either order. Count the newest successful
    # snapshot in the selected competition, not the first cached copy.
    for match in sorted(matches, key=lambda row: row.get("last_success") or 0, reverse=True):
        source = match.get("source_id")
        if not _five(match) or (source_id and source != source_id):
            continue
        if tournament_id is not None and _label(match.get("tournament_id")) != str(tournament_id):
            continue
        home, away = _team_names(match)
        home_side, away_side = _key(home) == _key(team), _key(away) == _key(team)
        if home_side and away_side:
            continue
        if home_side or away_side:
            opponent_name = away if home_side else home
        else:
            labels = _sides_and_rosters(match)
            if _key(team) not in labels:
                continue
            others = [label for key, label in labels.items() if key != _key(team)]
            opponent_name = others[0] if len(others) == 1 else None
        played_at = _date(match.get("date"))
        if not played_at:
            unknown_dates += 1
            if start or end:
                continue
        elif (start and played_at < start) or (end and played_at > end):
            continue
        mid, tid = match.get("match_id"), match.get("tournament_id")
        canonical = match.get("canonical_match_id")
        identity = (("linked", str(canonical)) if canonical else
                    (source, str(tid), str(mid)) if source and tid is not None and mid is not None else None)
        if identity:
            if identity in seen:
                continue
            seen.add(identity)
        if match.get("stale"):
            stale += 1
        own = other = None
        if home_side or away_side:
            own = _count(match.get("home_score" if home_side else "away_score"))
            other = _count(match.get("away_score" if home_side else "home_score"))
        if own is not None and other is not None:
            scored += own
            conceded += other
            wins += int(own > other)
            draws += int(own == other)
            losses += int(own < other)
        lines.append({
            "date": played_at.isoformat() if played_at else None,
            "opponent": opponent_name,
            "goals_for": own, "goals_against": other,
            "tournament": match.get("tournament_name"), "protocol_url": match.get("protocol_url"),
            "source_id": source, "match_id": mid, "tournament_id": tid,
        })
        recorded = set()
        for row in match.get("players") or ():
            if _key(row.get("team")) != _key(team):
                continue
            # A Nagradion participant can have a different ID each season.
            # Only an explicit public profile joins those registrations.
            public = row.get("public_profile_id")
            pid = public or row.get("player_id") or row.get("player_url")
            if not pid:
                # Never merge namesakes just because a roster only lists a name.
                unknown_names += 1
                continue
            key = source, bool(public), str(pid)
            if key in recorded:
                continue
            recorded.add(key)
            player = players.setdefault(key, {
                "source_id": source, "player_id": str(pid),
                "name": _label(row.get("name")) or f"№ {pid}",
                "goals": None, "assists": None, "records": 0,
                "goals_known": 0, "assists_known": 0,
            })
            player["records"] += 1
            for field in ("goals", "assists"):
                val = _count(row.get(field))
                if val is not None and (row.get(field + "_known") is not False or val > 0):
                    player[field] = (player[field] or 0) + val
                    player[field + "_known"] += 1
        if not recorded:
            unknown_rosters += 1

    lines.sort(key=lambda row: (row["date"] or "", str(row["match_id"])), reverse=True)
    leaders = sorted((row for row in players.values() if row["goals"] or row["assists"]),
                     key=lambda row: (-(row["goals"] or 0), -(row["assists"] or 0), row["name"]))
    total = wins + draws + losses
    notes = []
    if not lines:
        notes.append("В выбранном периоде нет протоколов 5×5.")
    elif total < 5:
        notes.append("Меньше пяти матчей со счётом: выборка небольшая.")
    if unknown_dates:
        notes.append(f"Без даты: {unknown_dates}." + (" Не включены в период." if start or end else ""))
    if len(lines) != total:
        notes.append(f"Неизвестен итоговый счёт: {len(lines) - total}.")
    if stale:
        notes.append(f"Не обновились: {stale}. Использована последняя успешная версия.")
    if unknown_rosters:
        notes.append(f"Без идентифицированного состава: {unknown_rosters}.")
    if unknown_names:
        notes.append(f"Строки без ID не объединены по имени: {unknown_names}.")
    if any(p["goals_known"] < p["records"] or p["assists_known"] < p["records"] for p in players.values()):
        notes.append("Голы и передачи показаны только по известным событиям.")
    return {
        "team": _label(team), "source_id": source_id, "tournament_id": tournament_id,
        "since": start.isoformat() if start else None, "until": end.isoformat() if end else None,
        "results": lines[:8], "leaders": leaders[:6], "notes": notes,
        "coverage": {"matches": len(lines), "scored": total, "players": len(players),
                     "rosters": len(lines) - unknown_rosters, "undated": unknown_dates, "stale": stale},
        "totals": {"wins": wins, "draws": draws, "losses": losses,
                   "goals_for": scored if total else None, "goals_against": conceded if total else None},
    }


def register(app, *, read_matches, sources, read_diagnostics=None):
    @app.get("/api/staff/teams")
    def staff_teams():
        return {"teams": available_opponents(read_matches(), sources),
                "import_warnings": import_warnings(read_diagnostics)}

    @app.get("/api/staff/dossier")
    def staff_dossier(team: str = Query(..., min_length=1, max_length=180),
                      source_id: str | None = None, since: date | None = None,
                      until: date | None = None, tournament_id: str | None = None):
        if source_id and source_id not in sources:
            raise HTTPException(400, "Неизвестная лига")
        try:
            if tournament_id is not None and (not source_id or not re.fullmatch(r"[0-9]{1,16}", tournament_id)):
                raise ValueError("Укажите лигу и числовой ID турнира")
            data = build_dossier(read_matches(), team, source_id=source_id, since=since, until=until,
                                 tournament_id=tournament_id)
            data["import_warnings"] = import_warnings(read_diagnostics, {source_id} if source_id else None)
            return data
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
