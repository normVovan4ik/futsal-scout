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
        for ref in data.read(score, "scores", list):
            detail = data.value(ref)
            values = data.read(detail, "values", dict)
            if all(str(data.value(values.get(side))).isdigit() for side in ("home", "away")):
                matches[path] = data.read(row, "publicDate", str)
                break
    return sorted(matches, key=lambda path: (matches[path], path), reverse=True) if seen_tournament else None


def protocol_players(data):
    """Read names and events from the published teams block of a match."""
    for record in data.records("tournament", "teams"):
        teams = data.read(record, "teams", dict)
        sides = [data.read(teams, side, dict) for side in ("home", "away")]
        if all("lineup" in side for side in sides):
            break
    else:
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
                if player_id not in players or sum(stats.values()) > sum(players[player_id][key] for key in stats):
                    players[player_id] = entry
    return list(players.values()) if players else None
