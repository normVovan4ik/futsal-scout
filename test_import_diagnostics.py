"""Offline examples: real SQLite transactions and synthetic source responses only."""
import json
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

from bs4 import BeautifulSoup
from fastapi import HTTPException, Request

import db
import import_diagnostics as imports
import server
from import_adapters import BASE, league_url, parse_calendar, parse_protocol

OK = {"ok": True, "status_code": 200}
TITLE = "Футзал 26/27"


def html(source):
    return BeautifulSoup(source, "html.parser")


def nuxt(root):
    """Flatten references the same way as public __NUXT_DATA__ responses."""
    nodes = []

    def encode(value):
        index = len(nodes)
        nodes.append(None)
        if isinstance(value, dict):
            value = {key: encode(v) for key, v in value.items()}
        elif isinstance(value, list):
            value = [encode(item) for item in value]
        nodes[index] = value
        return index

    encode(root)
    return html('<script id="__NUXT_DATA__" type="application/json">' + json.dumps(nodes) + '</script>')


def calendar(count):
    # One future kickoff and an unrelated fixture must not inflate the denominator.
    fixtures = [{
        "tournamentId": 41, "route": f"/tournament41/match/{number}",
        "publicDate": "2026-11-01T20:00:00", "teams": {"home": {"name": "А"}, "away": {"name": "Б"}},
        "score": {"scores": [{"values": {"home": 1, "away": 0}}] if number <= count else []},
    } for number in range(1, count + 2)]
    return nuxt([*fixtures, {**fixtures[0], "tournamentId": 5, "route": "/tournament5/match/99"}])


def protocol(scorer=1, assist=None):
    lineup = [{"playerId": pid, "fullName": f"Игрок {pid}",
               "events": ([{"type": "goals", "count": 1}] if pid == scorer else [])
                         + ([{"type": "assists", "count": 1}] if pid == assist else [])} for pid in (1, 2)]
    return nuxt({"tournament": {}, "teams": {"home": {"name": "А", "lineup": [{"players": lineup}]},
                                             "away": {"name": "Б", "lineup": []}}})


class ImportHealthTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        override = patch.object(db, "DB_PATH", str(Path(temp.name) / "test.db"))
        override.start()
        self.addCleanup(override.stop)
        db.init_db()

    def tour(self, sid="ffge"):
        league = next(l for l in imports.diagnostics()["sources"] if l["source_id"] == sid)
        return next(t for t in league["tournaments"] if t["tournament_id"] == "41")

    def test_reconcile_retry_edit_and_idempotent_reimport(self):
        pages = {"19": html("<p>Протокол пока не опубликован</p>"), "20": html("<p>Изменился формат</p>")}

        def fetch(url):
            if url == league_url("ffge", 41):
                return calendar(20), OK
            mid = url.rsplit("/", 1)[1]
            self.assertEqual(url, league_url("ffge", 41, mid))
            return pages.get(mid) or protocol(), OK

        initial = imports.recheck("ffge", 41, fetch, title=TITLE)
        self.assertEqual((initial["checked"], initial["changed"], initial["failures"]), (20, 18, 2))
        tour = self.tour()
        self.assertEqual((tour["completed"], tour["loaded"], tour["need_attention"]), (20, 18, 2))
        self.assertEqual({m["match_id"]: m["status"] for m in tour["matches"] if not m["loaded"]},
                         {"19": "unpublished", "20": "parse_error"})
        self.assertEqual(len(imports.read_matches()), 18)
        del pages["20"]
        self.assertEqual(imports.recheck("ffge", "41", fetch, match_id=20)["changed"], 1)
        self.assertEqual(self.tour()["loaded"], 19)
        self.assertEqual(len(imports.read_matches()), 19)
        self.assertEqual(imports.diagnostics()["history"], [])
        pages["20"] = protocol(2)
        self.assertEqual(imports.recheck("ffge", 41, fetch, match_id=20)["changed"], 1)
        history = imports.diagnostics()["history"]
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["match_id"], "20")
        self.assertEqual([(c["player_id"], c["field"], c["before"], c["after"]) for c in history[0]["changes"]],
                         [("1", "goals", 1, 0), ("2", "goals", 0, 1)])
        self.assertEqual(imports.recheck("ffge", 41, fetch, match_id=20)["changed"], 0)
        self.assertEqual(imports.recheck("ffge", 41, fetch)["changed"], 0)
        self.assertEqual(imports.diagnostics()["history"], history)
        rows = imports.read_matches()
        self.assertEqual(len(rows), 19)
        match = next(m for m in rows if m["match_id"] == "20")
        self.assertEqual((match["format"], match["season"], match["date"]), ("5×5", "26/27", "2026-11-01"))
        self.assertEqual([p["goals"] for p in match["players"]], [0, 1])
        self.assertIsNone(match["players"][0]["played"])
        self.assertIsNone(match["players"][0]["assists"])
        summary, _ = db.get_source_snapshot("ffge:tournaments:v1", "41")
        self.assertEqual({p["player_id"]: p["goals"] for p in summary}, {1: 18, 2: 1})
        self.assertTrue(all(p["protocols_partial"] for p in summary))

    def test_failures_preserve_last_good_and_earlier_response_cannot_overwrite(self):
        imports.observe_calendar("ffge", 41, TITLE, calendar(1), OK, now=1)
        imports.observe_protocol("ffge", 41, TITLE, 1, protocol(), OK, now=2)
        for at, page, status, reason in [
            (3, None, {"status_code": 503}, "request_error"),
            (4, None, {}, "unknown"),
            (5, html("<div>???</div>"), OK, "parse_error"),
            (6, html("<p>Протокол не опубликован</p>"), OK, "unpublished"),
        ]:
            imports.observe_protocol("ffge", 41, TITLE, 1, page, status, now=at)
            record, = imports.read_matches()
            self.assertEqual((record["last_success"], record["stale"], record["import_status"]), (2, True, reason))
            self.assertEqual(record["players"][0]["goals"], 1)
        imports.observe_calendar("ffge", 41, TITLE, None, {"status_code": 429}, now=7)
        tour = self.tour()
        self.assertEqual((tour["completed"], tour["loaded"], tour["stale"], tour["status"]), (1, 1, 1, "request_error"))
        imports.observe_protocol("ffge", 41, TITLE, 1, protocol(2), OK, now=5)
        self.assertEqual(imports.read_matches()[0]["players"][0]["goals"], 1)
        self.assertEqual(imports.diagnostics()["history"], [])

    def test_fixture_batches_follow_calendar_revision(self):
        def fetch(url):
            return (calendar(3) if url.endswith("/calendar") else protocol()), OK

        with patch.object(imports, "BATCH", 2):
            result = imports.recheck("ekabyte", 41, fetch, title=TITLE)
            self.assertEqual(result["next"], 2)
            with self.assertRaises(ValueError):
                imports.recheck("ekabyte", 41, fetch, offset=2, revision=-1)
            last = imports.recheck("ekabyte", 41, fetch, offset=2, revision=result["revision"])
            self.assertEqual((last["checked"], last["next"]), (1, None))
            self.assertEqual(self.tour("ekabyte")["loaded"], 3)

    def test_background_refresh_preserves_newer_normalized_protocol(self):
        base = BASE["ffge"]

        def fetch(url):
            if url.endswith("/calendar"):
                return calendar(1), OK
            imports.observe_protocol("ffge", 41, TITLE, 1, protocol(2, assist=1), OK)
            return protocol(1), OK

        with patch.object(server, "get_soup_with_status", side_effect=fetch):
            rows, complete = server.refresh_public_protocols("ffge", "41", TITLE, base, Event())
        self.assertTrue(complete)
        self.assertEqual({p["player_id"]: p["goals"] for p in rows}, {1: 0, 2: 1})
        snapshot, _ = db.get_source_snapshot("ffge:protocols:41", "/tournament41/match/1")
        passer = next(p for p in snapshot if p["player_id"] == 1)
        self.assertEqual(passer["assists"], 1)
        self.assertTrue(passer["assists_known"])

    def test_old_cache_is_readable_and_official_totals_are_not_replaced(self):
        official = [{"player_id": 1, "division": TITLE, "goals": 100}]
        db.save_source_snapshot("ffge:tournaments:v1", "41", official)
        db.save_source_snapshot("ffge:protocols:41", "/tournament41/match/9",
                                [{"player_id": 1, "name": "Игрок 1", "matches_known": False, "goals": 1}])
        self.assertEqual(len(imports.read_matches()), 1)
        imports.observe_protocol("ffge", 41, TITLE, 9, None, {"status_code": 503})
        self.assertEqual(self.tour()["stale"], 1)
        imports.observe_protocol("ffge", 41, TITLE, 9, protocol(2), OK)
        self.assertEqual(db.get_source_snapshot("ffge:tournaments:v1", "41")[0], official)
        self.assertEqual(len(imports.read_matches()), 1)

    def test_joinsport_catalog_calendar_protocol_and_source_isolation(self):
        catalog = html('<a href="/tournament/41">Лига 5х5</a><a href="https://elsewhere.test/tournament/9">X</a>')
        games = html("""
            <table><tr><td><time datetime="2026-01-02"></time><a href="/team/1">А</a></td>
            <td><a href="/match/8">2 - 1</a></td><td><a href="/team/2">Б</a></td></tr>
            <tr><td><a href="/match/9">21:30</a></td></tr></table>
            <aside><a href="/match/18">1 - 2</a></aside><a href="https://elsewhere.test/match/19">1 - 2</a>""")
        roster = html("""<table class="protocol"><tr><th>Игрок</th><th>Команда</th><th>Г</th></tr>
            <tr><td><a href="/player/3">Игрок 3</a></td><td>А</td><td>2</td></tr></table>""")
        for sid in ("liga5x5", "ligastart"):
            self.assertEqual(imports.discover(sid, lambda url: (catalog, OK))["count"], 1)
            self.assertEqual(self.tour(sid)["tournament_name"], "Лига 5х5")
            pages = {league_url(sid, 41): games, league_url(sid, 41, 8): roster}
            self.assertEqual(imports.recheck(sid, 41, lambda url: (pages[url], OK))["changed"], 1)
            self.assertEqual(self.tour(sid)["completed"], 1)
        rows = imports.read_matches()
        self.assertEqual({row["source_id"] for row in rows}, {"liga5x5", "ligastart"})
        for row in rows:
            self.assertEqual((row["home_team"], row["away_team"], row["date"]), ("А", "Б", "2026-01-02"))
            self.assertEqual(row["players"][0]["goals"], 2)
            self.assertIsNone(row["players"][0]["assists"])
            self.assertTrue(row["protocol_url"].startswith(BASE[row["source_id"]] + "/match/8"))
        self.assertIsNone(parse_protocol("ligastart", html('<aside><a href="/player/5">N</a></aside>')))
        self.assertIsNone(parse_calendar("liga5x5", "41", html("<h1>Лига</h1>")))

    def test_only_loopback_same_origin_and_approved_numeric_selectors(self):
        def check(client, host, origin):
            headers = [(b"host", host.encode()), (b"origin", origin.encode())]
            imports._local(Request({"type": "http", "scheme": "http", "path": "/", "headers": headers,
                                     "client": (client, 32100), "server": ("localhost", 8001)}))

        check("127.0.0.1", "localhost:8001", "http://localhost:8001")
        for data in [("192.0.2.1", "localhost:8001", "http://localhost:8001"),
                     ("127.0.0.1", "localhost:8001", "https://elsewhere.test"),
                     ("127.0.0.1", "elsewhere.test", "http://elsewhere.test")]:
            with self.assertRaises(HTTPException) as error:
                check(*data)
            self.assertEqual(error.exception.status_code, 403)
        for sid, tid, mid in [("other", 41, 1), ("ffge", "https://elsewhere.test", 1), ("ffge", 41, "../"),
                              ("ekabyte", 41, 999)]:
            with self.assertRaises(ValueError):
                imports.recheck(sid, tid, lambda url: self.fail("Unexpected request"), match_id=mid)


if __name__ == "__main__":
    unittest.main()
