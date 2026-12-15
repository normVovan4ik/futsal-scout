"""Read the public calendar and match protocol data embedded in Nagradion pages."""

import json
import re


class PublicPageData:
    def __init__(self, soup):
        script = soup.select_one('script#__NUXT_DATA__[type="application/json"]')
        try:
            data = json.loads(script.string or "") if script else None
        except ValueError:
            data = None
        self.nodes = data if isinstance(data, list) else []

    def value(self, reference):
        if type(reference) is int and 0 <= reference < len(self.nodes):
            return self.nodes[reference]
        return None

    def records(self, *fields):
        return (node for node in self.nodes if isinstance(node, dict) and all(key in node for key in fields))

    def read(self, node, key, expected):
        value = self.value(node.get(key)) if isinstance(node, dict) else None
        return value if isinstance(value, expected) else expected()


def catalog_entries(data):
    for row in data.records("tour", "age", "sport", "period"):
        tour = data.read(row, "tour", dict)
        url = data.read(tour, "url", str)
        match = re.fullmatch(r"/tournament(\d+)/?", url)
        title = data.read(tour, "name", str)
        if match and title:
            yield match[1], title, data.read(row, "sport", str), data.read(row, "age", str)


def calendar_matches(data, tournament_id):
    """Return public match paths with an actual score in the calendar."""
    matches = {}
    seen_tournament = False
    for row in data.records("route", "tournamentId", "score"):
        if str(data.value(row["tournamentId"])) != str(tournament_id):
            continue
        seen_tournament = True
        path = data.read(row, "route", str)
        if not re.fullmatch(rf"/tournament{re.escape(str(tournament_id))}/match/\d+", path):
            continue
        score = data.read(row, "score", dict)
        result, _ = match_score(data, data.read(score, "scores", list))
        if result:
            matches[path] = data.read(row, "publicDate", str)
    return sorted(matches, key=lambda path: (matches[path], path), reverse=True) if seen_tournament else None


def match_score(data, scores):
    """Select the main result, never the penalty shootout or a period split."""
    for ref in scores:
        score = data.value(ref)
        if data.read(score, "type", str) not in ("", "main"):
            continue
        values = data.read(score, "values", dict)
        pair = [data.value(values.get(side)) for side in ("home", "away")]
        if all(re.fullmatch(r"[0-9]{1,3}", str(number)) for number in pair):
            return {"home_score": int(pair[0]), "away_score": int(pair[1])}, data.value(score.get("id"))
    return {}, None


def lineup_record(data):
    for record in data.records("tournament", "teams"):
        teams = data.read(record, "teams", dict)
        sides = [data.read(teams, side, dict) for side in ("home", "away")]
        if all("lineup" in side for side in sides):
            return record, sides
    return None, []


def empty_lineups(data, sides):
    """Missing fields/unknown player rows are a parsing failure, not an empty protocol."""
    for team in sides:
        groups = data.value(team.get("lineup"))
        if not isinstance(groups, list):
            return False
        for ref in groups:
            group = data.value(ref)
            if not isinstance(group, dict) or data.value(group.get("players")) != []:
                return False
    return bool(sides)


def _timeline_assists(data, sides, players):
    # Nagradion may list assists solely under the goal in the match timeline.
    # Bind the timeline to this exact pair of teams, not a related result widget.
    team_ids = [data.value(team.get("id")) for team in sides]
    if not all(team_ids):
        return
    for block in data.records("teams", "timeline", "events"):
        teams = data.read(block, "teams", dict)
        if [data.value(data.read(teams, side, dict).get("id")) for side in ("home", "away")] != team_ids:
            continue
        assists, seen = {}, set()
        for ref in data.read(block, "events", list):
            event = data.value(ref)
            if data.read(event, "icon", str) != "goal":
                continue
            side = data.read(event, "team", str)
            if side not in ("home", "away"):
                continue
            team = data.read(sides[0 if side == "home" else 1], "name", str)
            author = data.read(data.read(event, "author", dict), "playerId", int)
            scorer = players.get(author)
            if not team or not scorer or scorer["team"] != team or not scorer["goals"]:
                continue
            scores = data.read(event, "scores", dict)
            progress = tuple(data.value(scores.get(key)) for key in ("home", "away"))
            if not all(str(n).isdigit() for n in progress) or progress in seen:
                continue
            seen.add(progress)
            for pid in {data.read(data.value(k), "playerId", int) for k in data.read(event, "assistants", list)}:
                if pid in players and pid != author and players[pid]["team"] == team:
                    assists[pid] = assists.get(pid, 0) + 1
        for pid, count in assists.items():
            # Never sum the same event twice across the roster and the timeline.
            players[pid]["assists"] = max(count, players[pid]["assists"] or 0)
            players[pid]["assists_known"] = True
        break


def protocol_players(data, *, sides=None):
    """Read names and events from the published teams block of a match."""
    if sides is None:
        _, sides = lineup_record(data)
    if not sides:
        return None

    fields = {"goals": "goals", "assists": "assists", "yellows": "yellow_cards", "reds": "red_cards"}
    players = {}
    for team in sides:
        team_name = data.read(team, "name", str)
        for group_ref in data.read(team, "lineup", list):
            group = data.value(group_ref)
            for ref in data.read(group, "players", list):
                player = data.value(ref)
                player_id = data.read(player, "playerId", int)
                name = data.read(player, "fullName", str)
                if not player_id or not name:
                    continue
                has_events = isinstance(data.value(player.get("events")), list)
                stats = dict.fromkeys(fields.values(), 0)
                for event_ref in data.read(player, "events", list):
                    event = data.value(event_ref)
                    key = fields.get(data.read(event, "type", str))
                    if key:
                        stats[key] += data.read(event, "count", int) or 1
                member_id = data.read(player, "memberId", int)
                entry = {
                    "name": name, "player_id": player_id, "team": team_name,
                    **({"public_profile_id": member_id} if member_id > 0 else {}),
                    "protocol_matches": 1, "matches": 0, "matches_known": False,
                    "assists_known": False, **stats,
                }
                if not has_events:
                    entry.update(dict.fromkeys(fields.values()))
                if player_id not in players or (has_events and (
                        players[player_id]["goals"] is None
                        or sum(stats.values()) > sum(players[player_id][key] for key in stats))):
                    players[player_id] = entry
    _timeline_assists(data, sides, players)
    return list(players.values()) if players else None
