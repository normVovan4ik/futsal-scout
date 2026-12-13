import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from bs4 import BeautifulSoup
import db
import server
import import_diagnostics
from career_sources import parse_joinsport_profile_rows
from test_futsal_integration import asgi_request

PROFILE = '''
<table class="table--player">
<tr class="table__head-total"><td></td><td>149</td><td>53</td><td>100</td><td>0</td></tr>
<tr class="table__head"><th></th><th>И</th><th>Г (Пн.)</th><th>Пас</th><th>ЖК</th></tr>
<tr class="table__head-total"><td>2026-2027</td><td>9</td><td>10</td><td>7</td><td>1</td></tr>
<tr class="table__season-total"><td><a href="/team/123">Клуб 67</a></td><td>9</td><td>10 (1)</td><td>7</td><td>1</td></tr>
<tr class="table__head-total"><td>2025-2026</td><td>5</td><td>3</td><td>0</td><td>-</td></tr>
<tr class="table__season-total"><td><a href="/team/123">Клуб 67</a></td><td>5</td><td>3</td><td>0</td><td>-</td></tr>
</table>
'''


class ProfileCompleteness(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        override = patch.object(db, "DB_PATH", str(Path(temp.name) / "case.sqlite"))
        override.start()
        self.addCleanup(override.stop)
        db.init_db()

    def test_profile_rows_preserve_seasons_zero_and_unknown(self):
        rows = parse_joinsport_profile_rows(BeautifulSoup(PROFILE, "html.parser"))
        self.assertEqual([(x["season"], x["career_stats"]["goals"]) for x in rows],
                         [("2026/27", 10), ("2025/26", 3)])
        self.assertEqual(rows[1]["career_stats"]["assists"], 0)
        self.assertIsNone(rows[1]["career_stats"]["yellow_cards"])
        self.assertNotIn("red_cards", rows[0]["career_stats"])

    def test_selected_profile_does_not_need_whole_tournament_to_show_seasons(self):
        old = {"source_id":"liga5x5", "tournament_id":"10", "match_id":"400",
               "tournament_name":"Сезон 2026/27 5×5", "season":"2026/27", "format":"5×5",
               "players":[{"player_id":"1967","name":"Тестов Игрок","team":"Клуб 67",
                           "played":True,"in_protocol":True,"goals":2}]}
        import_diagnostics.save_protocol(old)
        accounts = [{"source_id":"liga5x5","player_id":"1967","imported_only":True}]
        with patch.object(server,"get_soup",return_value=BeautifulSoup(PROFILE,"html.parser")) as get:
            code, raw = asyncio.run(asgi_request("/api/career","POST",
                                                  {"accounts":accounts,"refresh_profile":True}))
            get.assert_called_once_with("https://liga5x5.ru/player/1967?season_id=all")
        response = json.loads(raw)
        self.assertEqual(code, 200)
        self.assertEqual(response["totals"]["goals"], 5)
        self.assertIn("goals", response["partial"])
        self.assertEqual(response["totals"]["assists"], 7)
        self.assertTrue(any(row["values"]["goals"] == 10 and "goals" in row["excluded"]
                            for row in response["items"]))
        with patch.object(server,"get_soup",return_value=None) as get:
            code, raw = asyncio.run(asgi_request("/api/career","POST",
                                                   {"accounts":accounts,"season":"2025/26"}))
            get.assert_not_called()
        past = json.loads(raw)
        self.assertEqual(code, 200)
        self.assertEqual((past["totals"]["goals"], past["totals"]["assists"]), (3,0))

    def test_nagradion_public_member_retains_older_protocols(self):
        from test_import_diagnostics import nuxt
        from import_adapters import parse_protocol
        page = nuxt({"tournament": {}, "teams": {
            "home": {"name": "Клуб", "lineup": [{"players": [{
                "playerId": 240067, "memberId": 1967, "fullName": "Тестов Игрок",
                "events": [{"type": "goals", "count": 1}]}]}]},
            "away": {"name": "Соперник", "lineup": []},
        }})
        parsed = parse_protocol("ffge", page)
        self.assertEqual(parsed["players"][0]["public_profile_id"], 1967)
        shell = {"source_id":"ffge", "tournament_id":"10", "tournament_name":"Футзал 26/27",
                 "format":"5×5","season":"2026/27"}
        import_diagnostics.save_protocol({**shell, **parsed, "match_id":"400"})
        import_diagnostics.save_protocol({**shell, "match_id":"399", "players":[{
            "player_id":"240067","name":"Тестов Игрок","team":"Клуб",
            "played":True,"in_protocol":True,"goals":2}]})
        for pid in ("240067", "1967"):
            code, raw = asyncio.run(asgi_request("/api/career","POST",{
                "accounts":[{"source_id":"ffge","player_id":pid}]}))
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(raw)["totals"]["goals"], 3)
        local, = server.search_imported_accounts("Тестов Игрок").values()
        self.assertEqual((local["player_id"], local["protocol_matches"]), ("1967", 2))
        self.assertTrue(local["player_url"].endswith("/player/1967"))

    def test_profile_failure_keeps_published_seasons_and_reports_stale(self):
        stats = parse_joinsport_profile_rows(BeautifulSoup(PROFILE, "html.parser"))
        with patch.object(db, "time", return_value=1):
            db.save_source_snapshot("liga5x5", "joinsport-profile-v1:1968", stats)
        with patch.object(server, "get_soup", return_value=None):
            code, raw = asyncio.run(asgi_request("/api/career","POST",{
                "accounts":[{"source_id":"liga5x5","player_id":"1968"}], "refresh_profile":True
            }))
        result = json.loads(raw)
        self.assertEqual(code, 200)
        self.assertEqual(result["totals"]["goals"], 13)
        self.assertEqual(result["profile_status"][0]["status"], "stale")
