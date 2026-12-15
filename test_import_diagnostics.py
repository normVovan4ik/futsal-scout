"""Offline examples: real SQLite transactions and synthetic source responses only."""
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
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
        self.assertEqual((initial["status"], initial["saved"], initial["loaded"]), ("partial", 18, 18))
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
                         [("1", "played", True, None), ("1", "goals", 1, 0),
                      ("2", "played", None, True), ("2", "goals", 0, 1)])
        self.assertEqual(imports.recheck("ffge", 41, fetch, match_id=20)["changed"], 0)
        self.assertEqual(imports.recheck("ffge", 41, fetch)["changed"], 0)
        self.assertEqual(imports.diagnostics()["history"], history)
        rows = imports.read_matches()
        self.assertEqual(len(rows), 19)
        match = next(m for m in rows if m["match_id"] == "20")
        self.assertEqual((match["format"], match["season"], match["date"]), ("5×5", "26/27", "2026-11-01"))
        self.assertEqual([p["goals"] for p in match["players"]], [0, 1])
        self.assertIsNone(match["players"][0]["played"])
        self.assertTrue(match["players"][1]["played"])  # a goal is evidence beyond a listing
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

        def fetch(url, **kwargs):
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

    def test_calendar_only_is_not_protocol_success_and_empty_is_distinct(self):
        calls = []
        def fetch(url):
            calls.append(url)
            return html("<p>Нет завершённых матчей</p>"), OK

        reply = imports.recheck("ffge", 41, fetch)
        self.assertEqual((reply["status"], reply["calendar_loaded"], reply["saved"]), ("empty", True, 0))
        self.assertEqual(calls, [league_url("ffge", 41)])
        self.assertIsNone(self.tour()["last_protocol_success"])
        self.assertIsNotNone(self.tour()["success_at"])
        self.assertEqual(self.tour()["future"], 0)
        upcoming = imports.recheck("ffge", 41, lambda _: (calendar(0), OK))
        self.assertEqual((upcoming["status"], upcoming["future"], upcoming["checked"]), ("empty", 1, 0))
        self.assertEqual(imports.read_matches(), [])

    def test_progress_recovers_from_sqlite_not_from_browser_and_keeps_old_schema(self):
        with closing(db.get_db()) as conn, conn:
            for statement in imports.SCHEMA[:3]:  # pre-progress database
                conn.execute(statement)
            conn.execute("INSERT INTO favorites(name, notes) VALUES('Имя Фамилия', 'не менять')")
            conn.execute("INSERT INTO player_avatars(player_name, avatar) VALUES('игрок', 'мой аватар')")
        self.assertEqual(imports.read_matches(), [])
        calls = []
        def fetch(url):
            calls.append(url)
            return (calendar(5) if url.endswith("/calendar") else protocol()), OK

        first = imports.recheck("ffge", 41, fetch, title=TITLE, batch_size=2)
        self.assertEqual((first["processed"], first["saved"], self.tour()["next"]), (2, 2, 2))
        self.assertEqual([m["status"] for m in self.tour()["matches"]].count("pending"), 3)
        # Neither a changed background calendar nor a loaded catalog may rewind this pass.
        self.assertIsNone(imports.observe_calendar("ffge", 41, "Фоновый", calendar(1), OK))
        imports.observe_calendar("ffge", 41, "Фоновый", calendar(5), OK)
        self.assertEqual(self.tour()["tournament_name"], TITLE)
        db.init_db()
        calls.clear()
        resumed = imports.recheck("ffge", 41, fetch, batch_size=2)
        self.assertTrue(resumed["resumed"])
        self.assertFalse(resumed["calendar_loaded"])
        self.assertEqual((resumed["offset"], resumed["processed"], resumed["next"]), (2, 4, 4))
        self.assertEqual(calls, [league_url("ffge", 41, 3), league_url("ffge", 41, 4)])
        with self.assertRaises(ValueError):
            imports.recheck("ffge", 41, fetch, offset=2, revision=first["revision"])
        finished = imports.recheck("ffge", 41, fetch, offset=4, revision=resumed["revision"])
        self.assertEqual((finished["next"], finished["loaded"], self.tour()["next"]), (None, 5, None))
        self.assertEqual(len(imports.read_matches()), 5)
        with closing(db.get_db()) as conn:
            self.assertEqual(conn.execute("SELECT notes FROM favorites").fetchone()[0], "не менять")
            self.assertEqual(conn.execute("SELECT avatar FROM player_avatars").fetchone()[0], "мой аватар")

    def test_restriction_stops_current_pass_and_next_explicit_action_can_resume(self):
        calls = []
        def fetch(url):
            calls.append(url)
            if url.endswith("/calendar"):
                return calendar(5), OK
            if url.endswith("/2"):
                return None, {"status_code": 429}
            return protocol(), OK

        failed = imports.recheck("ffge", 41, fetch)
        self.assertEqual(calls, [league_url("ffge", 41), league_url("ffge", 41, 1), league_url("ffge", 41, 2)])
        self.assertTrue(failed["blocked"])
        self.assertEqual((failed["status"], failed["saved"], failed["next"]), ("request_error", 1, None))
        self.assertEqual((self.tour()["loaded"], self.tour()["next"]), (1, 1))
        self.assertIn("429", failed["detail"])
        retry = imports.recheck("ffge", 41, lambda _: (protocol(), OK))
        self.assertEqual((retry["offset"], retry["saved"], retry["loaded"]), (1, 4, 5))

    def test_current_attempt_failure_differs_from_saved_count(self):
        imports.record_calendar("ffge", 41, TITLE, [{"match_id": 1}])
        imports.observe_protocol("ffge", 41, TITLE, 1, protocol(), OK)
        last_good = self.tour()["last_protocol_success"]
        def timeout(_):
            raise TimeoutError
        for fetch, expected in [
            (timeout, "request_error"), (lambda _: (None, {"status_code": 502}), "request_error"),
            (lambda _: (html("<div id='app'></div>"), OK), "parse_error"),
            (lambda _: (html("<p>Протокол не опубликован</p>"), OK), "unpublished"),
        ]:
            with self.subTest(expected):
                reply = imports.recheck("ffge", 41, fetch, match_id=1)
                self.assertEqual((reply["status"], reply["saved"], reply["loaded"]), (expected, 0, 1))
                self.assertTrue(reply["detail"])
                self.assertEqual(self.tour()["last_protocol_success"], last_good)
                self.assertTrue(imports.read_matches()[0]["stale"])
        self.assertEqual(imports.diagnostics()["history"], [])
        unchanged = imports.recheck("ffge", 41, lambda _: (protocol(), OK), match_id=1)
        self.assertEqual((unchanged["saved"], unchanged["changed"], unchanged["loaded"]), (1, 0, 1))

    def test_late_calendar_cannot_launch_outdated_protocol_requests(self):
        calls = []
        def fetch(url):
            calls.append(url)
            imports.record_calendar("ffge", 41, "Новый", [{"match_id": 8}])
            return calendar(1), OK

        response = imports.recheck("ffge", 41, fetch)
        self.assertEqual(response["status"], "ignored")
        self.assertEqual(calls, [league_url("ffge", 41)])
        self.assertEqual([m["match_id"] for m in self.tour()["matches"]], ["8"])
        self.assertEqual(imports.read_matches(), [])

    def test_overlap_does_not_queue_network_or_replace_newer_scorer(self):
        imports.record_calendar("ffge", 41, TITLE, [{"match_id": 1}])
        started, release = Event(), Event()
        def delayed(_):
            started.set()
            self.assertTrue(release.wait(5))
            return protocol(1), OK

        with ThreadPoolExecutor(max_workers=1) as pool:
            old = pool.submit(imports.recheck, "ffge", 41, delayed, match_id="1")
            try:
                self.assertTrue(started.wait(5))
                with self.assertRaises(imports.ImportBusy):
                    imports.recheck("ffge", "41", lambda _: self.fail("duplicate request"))
                imports.observe_protocol("ffge", 41, TITLE, 1, protocol(2), OK)
                self.assertEqual(imports.recheck("ekabyte", 41, lambda _: (calendar(0), OK))["checked"], 0)
            finally:
                release.set()
            self.assertEqual(old.result()["status"], "ignored")
        self.assertEqual([row["goals"] for row in imports.read_matches()[0]["players"]], [0, 1])
        self.assertEqual(imports.diagnostics()["history"], [])

    def test_catalog_failure_keeps_success_and_late_list_is_ignored(self):
        catalog = html('<a href="/tournament/41">Футзал 5×5</a>')
        successful = imports.discover("liga5x5", lambda _: (catalog, OK))
        self.assertEqual(successful["count"], 1)
        def league():
            return next(s for s in imports.diagnostics()["sources"] if s["source_id"] == "liga5x5")
        success_at = league()["catalog_success_at"]
        def delayed(_):
            imports.discover("liga5x5", lambda _: (None, {"status_code": 502}))
            return html('<a href="/tournament/41">Устаревший заголовок</a>'), OK

        self.assertEqual(imports.discover("liga5x5", delayed)["status"], "ignored")
        self.assertEqual((league()["catalog_status"], league()["catalog_success_at"]), ("request_error", success_at))
        self.assertEqual(self.tour("liga5x5")["tournament_name"], "Футзал 5×5")
        self.assertIsNone(league()["last_protocol_success"])
        self.assertEqual(imports.read_matches(), [])

    def test_rounds_are_bounded_deduplicated_and_partial_data_is_preserved(self):
        base = league_url("ligastart", 41)
        urls = [base + f"?round_id={rid}&type=dates" for rid in (2, 3, 4)]
        calls = []
        def calendar_parser(sid, tid, page, *, meta):
            if page == "main":
                meta["round_urls"] = [urls[0], urls[0], "https://elsewhere.test/calendar?round_id=5", *urls[1:]]
                return [{"match_id": 1}]
            return [{"match_id": 1}, {"match_id": 2}]

        roster = html("""<table class="protocol"><tr><th>Игрок</th><th>Команда</th><th>Г</th></tr>
            <tr><td><a href="/player/3">Игрок 3</a></td><td>А</td><td>1</td></tr></table>""")
        def fetch(url):
            calls.append(url)
            if url == base:
                return "main", OK
            if url == urls[0]:
                return "extra", OK
            if url == urls[1]:
                return None, {"status_code": 502}
            if url == urls[2]:
                return "last", OK
            return roster, OK

        with patch.object(imports, "parse_calendar", side_effect=calendar_parser):
            reply = imports.recheck("ligastart", 41, fetch, title=TITLE)
            self.assertEqual((reply["status"], reply["total"], reply["saved"]), ("partial", 2, 2))
            self.assertIn("502", reply["detail"])
            self.assertEqual(calls, [base, *urls, league_url("ligastart", 41, 1), league_url("ligastart", 41, 2)])
            calls.clear()
            def blocked(url):
                if url == urls[0]:
                    calls.append(url)
                    return None, {"status_code": 403, "blocked": True}
                return fetch(url)

            stopped = imports.recheck("ligastart", 41, blocked, title=TITLE)
            self.assertEqual((stopped["status"], stopped["loaded"], stopped["saved"]), ("request_error", 2, 0))
            self.assertEqual(calls, [base, urls[0]])
            self.assertEqual(self.tour("ligastart")["completed"], 2)

    def test_optional_events_add_scorer_retain_stronger_copy_and_stop_on_access_limit(self):
        sid, tid = "liga5x5", "41"
        games = html("""<table>
          <tr><td><a href="/team/1">Дом</a></td><td><a href="/match/8">1 - 0</a></td>
              <td><a href="/team/2">Гости</a></td></tr>
          <tr><td><a href="/match/9">0 - 0</a></td></tr></table>""")
        roster = html("""<a href="/match/8?active=events">События</a>
            <table class="protocol"><tr><th>Игрок</th><th>Команда</th><th>Г</th></tr>
            <tr><td><a href="/player/3">Игрок 3</a></td><td>Дом</td><td>0</td></tr></table>""")
        timeline = html("""<a class="blk-matchheader__score-list" href="/match/8"></a>
            <div class="timeline__item"><div class="timeline__event">
            <i class="timeline__icon" title="Гол"></i><a class="timeline__name" href="/player/4">Игрок 4</a>
            </div><div class="timeline__event"></div></div>""")
        extra = BASE[sid] + "/match/8?active=events"
        pages = {league_url(sid, tid): (games, OK), league_url(sid, tid, 8): (roster, OK),
                 extra: (None, {"status_code": 429, "blocked": True})}
        calls = []
        def fetch(url):
            calls.append(url)
            return pages[url]

        limited = imports.recheck(sid, tid, fetch, title=TITLE)
        self.assertEqual(calls, list(pages))
        self.assertTrue(limited["blocked"])
        self.assertEqual((limited["warnings"], limited["saved"], limited["loaded"]), (1, 1, 1))
        first, = imports.read_matches()
        self.assertFalse(first["stale"])
        self.assertEqual(first["import_status"], "partial")
        pages[extra] = timeline, OK
        complete = imports.recheck(sid, tid, fetch, match_id=8)
        self.assertEqual((complete["status"], complete["saved"], complete["loaded"]), ("ok", 1, 1))
        richer, = imports.read_matches()
        extra_player = next(p for p in richer["players"] if p["player_id"] == "4")
        self.assertEqual((extra_player["in_protocol"], extra_player["played"], extra_player["goals"]), (False, True, 1))
        self.assertIsNone(extra_player["assists"])
        pages[extra] = None, {"status_code": 502}
        fallback = imports.recheck(sid, tid, fetch, match_id=8)
        self.assertEqual((fallback["status"], fallback["saved"], fallback["loaded"]), ("partial", 0, 1))
        self.assertIn("502", fallback["detail"])
        current, = imports.read_matches()
        self.assertTrue(current["stale"])
        self.assertEqual(current["last_success"], richer["last_success"])
        self.assertEqual(current["players"], richer["players"])
        self.assertEqual(len(imports.diagnostics()["history"]), 1)

    def test_interrupted_inside_batch_resumes_after_last_committed_match(self):
        def interrupted(url):
            if url.endswith("/calendar"):
                return calendar(3), OK
            if url.endswith("/2"):
                raise RuntimeError("process stopped")
            return protocol(), OK

        with self.assertRaisesRegex(RuntimeError, "process stopped"):
            imports.recheck("ffge", 41, interrupted, title=TITLE)
        self.assertEqual((self.tour()["loaded"], self.tour()["next"]), (1, 1))
        db.init_db()
        requests = []

        def resume(url):
            requests.append(url)
            return protocol(), OK

        result = imports.recheck("ffge", 41, resume)
        self.assertEqual(requests, [league_url("ffge", 41, 2), league_url("ffge", 41, 3)])
        self.assertEqual((result["resumed"], result["loaded"], result["next"]), (True, 3, None))
        self.assertEqual(imports.diagnostics()["history"], [])

    def test_cursor_and_protocol_rollback_as_one_unit(self):
        def fetch(url):
            return (calendar(1) if url.endswith("/calendar") else protocol()), OK

        with patch.object(imports, "_sync_nagradion", side_effect=RuntimeError("failed before commit")):
            with self.assertRaisesRegex(RuntimeError, "before commit"):
                imports.recheck("ffge", 41, fetch, title=TITLE)
        self.assertEqual((self.tour()["loaded"], self.tour()["next"]), (0, 0))
        self.assertTrue(imports.recheck("ffge", 41, fetch)["resumed"])
        self.assertEqual((self.tour()["loaded"], self.tour()["next"]), (1, None))

    def test_old_background_pass_cannot_replace_a_manual_correction_or_its_status(self):
        import match_staff
        import player_career

        imports.observe_calendar("ffge", 41, TITLE, calendar(1), OK, now=1)
        imports.observe_protocol("ffge", 41, TITLE, 1, protocol(1), OK, now=2)
        # The background job started at t=3 but had to wait for other fixtures.
        imports.observe_calendar("ffge", 41, TITLE, calendar(1), OK, now=3)
        imports.observe_protocol("ffge", 41, TITLE, 1, protocol(2), OK, now=4)
        for at, page, status in ((5, protocol(1), OK), (6, None, {"status_code": 502})):
            response = imports.observe_protocol("ffge", 41, TITLE, 1, page, status,
                                                now=at, background_since=3)
            self.assertEqual(response["status"], "ignored")
        same = imports.observe_protocol("ffge", 41, TITLE, 1, protocol(2), OK, now=7)
        self.assertFalse(same["changed"])
        self.assertEqual(len(imports.diagnostics()["history"]), 1)
        matches = imports.read_matches()
        self.assertEqual(len(matches), 1)
        self.assertFalse(matches[0]["stale"])
        for pid, goals in ((1, 0), (2, 1)):
            account = {"source_id": "ffge", "player_id": pid}
            career = player_career.build_career([account], matches, [], sources=server.SOURCES)
            self.assertEqual(career["totals"]["goals"], goals)
        self.assertEqual(match_staff.build_dossier(matches, "А")["leaders"][0]["name"], "Игрок 2")
        index = db.get_source_snapshot("ffge:tournaments:v1", "41")[0]
        self.assertEqual({p["player_id"]: p["goals"] for p in index}, {1: 0, 2: 1})

    def test_incomplete_success_preserves_roster_last_success_and_score(self):
        from test_futsal_integration import match
        full = match()
        imports.save_protocol(full, now=1)
        for at, missing in enumerate([
            {**full, "players": full["players"][:1]},
            {**full, "players": [{**full["players"][0], "goals": None}, full["players"][1]]},
            {**full, "away_score": None},
        ], start=2):
            reply = imports.save_protocol(missing, now=at)
            self.assertTrue(reply["kept"])
            self.assertFalse(reply["changed"])
            row, = imports.read_matches()
            self.assertEqual((row["last_success"], row["stale"], row["import_status"]), (1, True, "partial"))
            self.assertEqual((len(row["players"]), row["players"][0]["goals"], row["away_score"]), (2, 1, 0))
        self.assertEqual(imports.diagnostics()["history"], [])
        corrected = match(scorer="43")
        corrected["home_score"] = 2
        corrected["players"][1]["goals"] = 2
        self.assertTrue(imports.save_protocol(corrected, now=5)["changed"])
        self.assertFalse(imports.save_protocol(corrected, now=6)["changed"])
        change, = imports.diagnostics()["history"]
        self.assertEqual([c["field"] for c in change["changes"]], ["home_score", "goals", "goals"])
        self.assertEqual(imports.read_matches()[0]["home_score"], 2)
        self.assertFalse(imports.read_matches()[0]["stale"])

    def test_empty_table_not_unpublished_or_template_and_retry_stays_local(self):
        shell = html("<main id='app'></main>")
        empty = html("<table><tr><th>Турнир</th></tr></table>")
        roster = html("<table class='protocol'><tr><th>Игрок</th><th>Г</th></tr></table>")
        sid = "ligastart"
        self.assertEqual(imports.discover(sid, lambda _: (empty, OK))["status"], "empty_catalog")
        self.assertEqual(imports.discover(sid, lambda _: (shell, OK))["status"], "parse_error")
        imports.record_calendar(sid, 41, TITLE, [{"match_id": 1}, {"match_id": 2}])
        requests = []
        def fetch(url):
            requests.append(url)
            return roster, OK
        reply = imports.recheck(sid, 41, fetch, match_id=2)
        self.assertEqual((reply["status"], reply["calendar_total"], reply["checked"]), ("empty_protocol", 2, 1))
        self.assertEqual(requests, [league_url(sid, 41, 2)])
        self.assertEqual(imports.read_matches(), [])

    def test_join_sport_icon_goal_reassigned_without_guestimate_on_missing_column(self):
        sid = "liga5x5"
        imports.record_calendar(sid, 41, TITLE, [
            {"match_id": 1, "home_team": "А", "away_team": "Б", "home_score": 1, "away_score": 0}])
        def page(scorer):
            rows = []
            for pid in (1, 2):
                icon = '<i title="Гол"></i>' if pid == scorer else ""
                rows.append(f'<li><a href="/player/{pid}">Игрок {pid}</a>{icon}</li>')
            return html('<ul class="protocol" data-team="А">' + "".join(rows) + "</ul>")
        for scorer in (1, 2, 2):
            reply = imports.recheck(sid, 41, lambda _: (page(scorer), OK), match_id=1)
            self.assertEqual(reply["status"], "ok")
        saved, = imports.read_matches()
        self.assertEqual([p["goals"] for p in saved["players"]], [0, 1])
        self.assertIsNone(saved["players"][0]["played"])
        self.assertIsNone(saved["players"][0]["assists"])
        self.assertEqual(len(imports.diagnostics()["history"]), 1)
        # A numeric table with no goals column is not a sparse icon list.
        row = {"home_team": "А", "away_team": "Б", "home_score": 0,
               "players": [{"team": "А", "goals": None}]}
        imports._reconcile_sparse_goals(row)
        self.assertIsNone(row["players"][0]["goals"])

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
