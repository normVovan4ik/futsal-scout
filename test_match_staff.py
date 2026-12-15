"""Local-only tests: no project database or external web requests."""
import unittest
from datetime import date

from fastapi import FastAPI, HTTPException

from match_staff import available_opponents, build_dossier, register


def fixture(mid=1, **edits):
    return dict({
        "source_id": "ffge", "tournament_id": "310", "tournament_name": "Кубок 5×5",
        "match_id": str(mid), "date": "2026-02-13T18:00:00", "format": "5×5",
        "home_team": "Рубин", "away_team": "Динамо", "home_score": 3, "away_score": 1,
        "protocol_url": "https://ffge.nagradion.ru/tournament310/match/" + str(mid),
        "players": [
            {"player_id": "11", "team": "Рубин", "name": "Первый", "goals": 2, "assists": None},
            {"player_id": "12", "team": "Рубин", "name": "Второй", "goals": 1, "assists": 1},
            {"player_id": "15", "team": "Динамо", "name": "Третий", "goals": 1, "assists": 0},
        ],
    }, **edits)


class MatchStaffTests(unittest.TestCase):
    def test_dossier_scope_latest_linked_result_and_public_identity(self):
        old = fixture(1, canonical_match_id="same", last_success=10)
        new = fixture(2, canonical_match_id="same", last_success=20, home_score=4,
                      players=[dict(name="П. Тест", team="Рубин", player_id="11",
                                    public_profile_id="77", goals=1)])
        other = fixture(3, tournament_id="555", players=[
            dict(name="П. Тест", team="Рубин", player_id="22", public_profile_id="77", goals=2),
            dict(name="Тёзка", team="Рубин", player_id="77", goals=1),
        ])
        rows = [old, other, new]
        teams = available_opponents(rows, {"ffge": {}})
        self.assertEqual([t["id"] for t in teams[0]["tournaments"]], ["310", "555"])
        for order in (rows, list(reversed(rows))):
            data = build_dossier(order, "Рубин")
            self.assertEqual(data["totals"]["goals_for"], 7)
            self.assertEqual([(p["name"], p["goals"]) for p in data["leaders"]],
                             [("П. Тест", 3), ("Тёзка", 1)])
        app = FastAPI()
        register(app, read_matches=lambda: rows, sources={"ffge": {}})
        dossier = next(r.endpoint for r in app.routes if r.path == "/api/staff/dossier")
        scope = dossier("Рубин", "ffge", tournament_id="310")
        self.assertEqual(scope["totals"]["goals_for"], 4)
        self.assertEqual(scope["coverage"]["matches"], 1)
        self.assertEqual(dossier("Рубин", "ffge", tournament_id="777")["results"], [])
        with self.assertRaises(HTTPException):
            dossier("Рубин", tournament_id="310")

    def test_known_format_only_and_away_team_perspective(self):
        matches = [fixture(i, format=f) for i, f in enumerate(
            ("5x5", "5Х5", "5×5", "5 x 5", "5v5", "7×7", None))]
        data = build_dossier(matches, "  динАмо ")
        self.assertEqual(data["totals"], {
            "wins": 0, "draws": 0, "losses": 5, "goals_for": 5, "goals_against": 15,
        })
        self.assertEqual([leader["name"] for leader in data["leaders"]], ["Третий"])
        self.assertEqual(data["results"][0]["opponent"], "Рубин")

    def test_date_range_inclusive_unknown_dates_and_insufficient_data(self):
        rows = [fixture(1), fixture(2, date="14.02.2026", home_score=0, away_score=0),
                fixture(3, date=None), fixture(4, date="2026-02-15", away_score=None)]
        d = build_dossier(rows, "Рубин", since=date(2026, 2, 14), until="2026-02-15")
        self.assertEqual(d["coverage"]["matches"], 2)
        self.assertEqual(d["coverage"]["scored"], 1)
        self.assertEqual(d["totals"]["draws"], 1)
        self.assertEqual(d["coverage"]["undated"], 1)
        self.assertTrue(d["notes"])
        self.assertEqual(d["results"][0]["match_id"], "4")
        self.assertIsNone(d["leaders"][0]["assists"])
        self.assertEqual(build_dossier(rows, "Рубин")["coverage"]["matches"], 4)
        self.assertIsNone(build_dossier(rows, "Рубин-2")["totals"]["goals_for"])
        with self.assertRaises(ValueError):
            build_dossier(rows, "Рубин", since="2026-04-20", until="2026-02-15")

    def test_no_fuzzy_match_deduplication(self):
        rows = [fixture(1, canonical_match_id="ok"), fixture(1, source_id="ekabyte", canonical_match_id="ok"),
                fixture(2), fixture(2, source_id="ekabyte"), fixture(2, source_id="ekabyte")]
        self.assertEqual(build_dossier(rows, "Рубин")["coverage"]["matches"], 3)
        self.assertEqual(build_dossier(rows, "Рубин", source_id="ekabyte")["coverage"]["matches"], 2)
        self.assertEqual(len(available_opponents(rows, {"ffge": {}, "ekabyte": {}})), 4)
        self.assertEqual(available_opponents([fixture(format=None)], {"ffge": {}}), [])

    def test_namesakes_and_missing_id_not_coalesced(self):
        people = [dict(name="А. Игрок", player_id=pid, team="Рубин", goals=goals)
                  for pid, goals in [(1, 4), (1, 4), (2, 1), (None, 5)]]
        data = build_dossier([fixture(players=people)], "Рубин")
        self.assertEqual([p["goals"] for p in data["leaders"]], [4, 1])
        self.assertTrue(any("без ID" in note for note in data["notes"]))

    def test_legacy_rosters_without_score_side_do_not_invent_a_result(self):
        rows = [fixture(home_team=None, away_team=None, stale=True)]
        self.assertEqual(len(available_opponents(rows, {"ffge": {}})), 2)
        data = build_dossier(rows, "Рубин")
        self.assertEqual(data["results"][0]["opponent"], "Динамо")
        self.assertEqual(data["coverage"]["scored"], 0)
        self.assertEqual(data["coverage"]["stale"], 1)
        self.assertIsNone(data["totals"]["goals_for"])
        self.assertEqual(data["leaders"][0]["name"], "Первый")

    def test_partial_import_does_not_look_like_an_empty_database(self):
        current = []
        status = {"source_id": "ffge", "name": "ФФГЕ", "loaded": 0}
        app = FastAPI()
        register(app, read_matches=lambda: current, sources={"ffge": {}, "ekabyte": {}},
                 read_diagnostics=lambda: {"sources": [status]})
        routes = {r.path: r.endpoint for r in app.routes}
        teams = routes["/api/staff/teams"]
        self.assertEqual(teams(), {"teams": [], "import_warnings": []})
        status["tournaments"] = [{"status": "partial", "detail": "Вторая вкладка не загрузилась",
                                  "checked_at": 8, "matches": [{"status": "request_error", "detail": "HTTP 502",
                                                                 "checked_at": 7}]}]
        self.assertIn("вкладка", teams()["import_warnings"][0]["reason"])
        current.append(fixture())
        self.assertEqual(len(teams()["teams"]), 2)
        dossier = routes["/api/staff/dossier"]
        self.assertEqual(dossier("Рубин", "ffge")["coverage"]["matches"], 1)
        self.assertEqual(dossier("Рубин", "ffge")["import_warnings"][0]["errors"], 2)
        self.assertEqual(dossier("Рубин", "ekabyte")["import_warnings"], [])

    def test_dossier_reads_corrections_on_every_request(self):
        current = [fixture()]
        app = FastAPI()
        register(app, read_matches=lambda: current, sources={"ffge": {"name": "ФФГЕ"}})
        routes = {r.path: r.endpoint for r in app.routes}
        read = routes["/api/staff/dossier"]
        self.assertEqual(len(routes["/api/staff/teams"]()["teams"]), 2)
        self.assertEqual(read("Рубин", "ffge")["leaders"][0]["name"], "Первый")
        first, second, _ = current[0]["players"]
        first["goals"], second["goals"] = 1, 2
        updated = read("Рубин", "ffge")
        self.assertEqual(updated["leaders"][0]["name"], "Второй")
        self.assertEqual(updated, read("Рубин", "ffge"))
        with self.assertRaises(HTTPException):
            read("Рубин", "unknown")


if __name__ == "__main__":
    unittest.main()
