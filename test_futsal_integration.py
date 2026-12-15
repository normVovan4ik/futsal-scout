"""Cross-feature regression with real SQLite and an in-process local HTTP client."""
import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import call, patch

import db
import import_diagnostics as imports
import server


def match(number=400, scorer="42"):
    return {
        "source_id": "ffge", "tournament_id": "10", "match_id": str(number),
        "tournament_name": "Футзал 2025/26", "season": "2025/26", "format": "5×5",
        "date": "2026-02-15", "protocol_url": f"https://ffge.nagradion.ru/tournament10/match/{number}",
        "home_team": "Урал Тест 67", "away_team": "Соперник 67", "home_score": 1, "away_score": 0,
        "players": [
            {"player_id": "42", "name": "Тестов Иван", "team": "Урал Тест 67",
             "in_protocol": True, "played": True, "goals": int(scorer == "42"), "assists": None},
            {"player_id": "43", "name": "Тестов Олег", "team": "Урал Тест 67",
             "in_protocol": True, "played": True, "goals": int(scorer == "43"), "assists": None},
        ],
    }


async def asgi_request(path, method="GET", body=None, headers=()):
    """Use the real ASGI router without network or an extra HTTP dependency."""
    messages = []
    payload = json.dumps(body, ensure_ascii=False).encode() if body is not None else b""
    replied = asyncio.Event()
    consumed = False
    url, _, query = path.partition("?")

    async def receive():
        nonlocal consumed
        if not consumed:
            consumed = True
            return {"type": "http.request", "body": payload, "more_body": False}
        await replied.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        messages.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body"):
            replied.set()

    await server.app({
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1", "method": method, "scheme": "http",
        "path": url, "raw_path": url.encode(), "query_string": query.encode(),
        "root_path": "", "server": ("127.0.0.1", 8001), "client": ("127.0.0.1", 44001),
        "headers": [(b"host", b"127.0.0.1:8001"), (b"content-type", b"application/json"), *headers],
    }, receive, send)
    status = next(m["status"] for m in messages if m["type"] == "http.response.start")
    return status, b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")


class FutsalIntegrationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        override = patch.object(db, "DB_PATH", str(Path(temp.name) / "test.db"))
        override.start()
        self.addCleanup(override.stop)
        db.init_db()

    def http(self, path, method="GET", body=None, headers=()):
        code, data = asyncio.run(asgi_request(path, method, body, headers))
        return code, json.loads(data)

    def career(self, player_id):
        code, data = self.http("/api/career", "POST", {
            "accounts": [{"source_id": "ffge", "player_id": str(player_id)}]
        })
        self.assertEqual(code, 200, data)
        return data["totals"]

    def test_protocol_edit_reaches_career_and_opponent_dossier(self):
        old = match()
        imports.record_calendar("ffge", "10", old["tournament_name"], [old])
        imports.save_protocol(old)
        self.assertEqual(self.career(42)["goals"], 1)
        self.assertEqual(self.career(43)["goals"], 0)
        self.assertIsNone(self.career(42)["assists"])

        from urllib.parse import urlencode
        url = "/api/staff/dossier?" + urlencode({"team": old["home_team"], "source_id": "ffge"})
        code, dossier = self.http(url)
        self.assertEqual(code, 200, dossier)
        self.assertEqual(dossier["leaders"][0]["name"], "Тестов Иван")

        amended = match(scorer="43")
        self.assertTrue(imports.save_protocol(amended)["changed"])
        self.assertEqual(self.career(42)["goals"], 0)
        self.assertEqual(self.career(43)["goals"], 1)
        self.assertEqual(self.http(url)[1]["leaders"][0]["name"], "Тестов Олег")
        self.assertFalse(imports.save_protocol(amended)["changed"])
        self.assertEqual(len(imports.read_matches()), 1)
        self.assertEqual(self.career(43)["goals"], 1)

    def test_search_and_card_use_corrected_protocol_not_old_cached_league_total(self):
        from urllib.parse import urlencode

        # This cache remains old after a scorer correction, mimicking the
        # provider exposing an outdated aggregate alongside a current protocol.
        stale = [{"source_id": "ffge", "source_name": "ФФГЕ", "player_id": str(pid),
                  "name": "Тестов " + name, "matches_known": True,
                  "matches": 1, "goals": g, "assists": None, "teams": []}
                 for pid, name, g in [(42, "Иван", 1), (43, "Олег", 0)]]

        def search_ffge(_q, status):
            status["ok"] = True
            return stale

        with (patch.object(server, "search_liga_source", return_value=[]),
              patch.object(server, "search_ekabyte_source", return_value=[]),
              patch.object(server, "search_ffge_source", side_effect=search_ffge)):
            imports.save_protocol(match(), now=100)
            imported = imports.save_protocol(match(scorer="43"), now=102)
            self.assertTrue(imported["changed"])
            imports.save_protocol(match(), now=101)
            imports.save_protocol(match(scorer="43"), now=103)
            status, found = self.http("/api/search?" + urlencode({"q": "Тестов"}))

        self.assertEqual(status, 200)
        self.assertEqual({p["name"]: p["total_goals"] for p in found["results"]},
                         {"Тестов Иван": 0, "Тестов Олег": 1})
        for player in found["results"]:
            account, = player["accounts"]
            self.assertEqual(account["goals"], self.career(account["player_id"])["goals"])
            self.assertEqual(account["teams"][0]["goals"], account["goals"])
            self.assertFalse(player["assists_known"])

    def test_snapshot_rejects_late_result(self):
        self.assertTrue(db.save_source_snapshot("ffge", "test", ["old"], fetched_at=100))
        self.assertTrue(db.save_source_snapshot("ffge", "test", ["new"], fetched_at=120))
        self.assertFalse(db.save_source_snapshot("ffge", "test", ["late"], fetched_at=110))
        self.assertEqual(db.get_source_snapshot("ffge", "test"), (["new"], 120))

    def test_first_import_feeds_search_career_and_staff_without_live_search(self):
        from urllib.parse import urlencode
        from test_import_diagnostics import calendar, protocol, OK

        with patch.object(server, "get_soup_with_status") as fetch:
            def fixture(url, **kwargs):
                if url.endswith("/calendar"):
                    page = calendar(1)
                    heading = page.new_tag("h1")
                    heading.string = "Футзал 2026/27"
                    page.insert(0, heading)
                    return page, OK
                return protocol(scorer=1), OK

            fetch.side_effect = fixture
            code, initial = self.http("/api/imports")
            self.assertEqual(code, 200)
            self.assertEqual(sum(x["loaded"] for x in initial["sources"]), 0)
            fetch.assert_not_called()
            code, imported = self.http("/api/imports/recheck", "POST", {
                "source_id": "ffge", "tournament_id": "41"
            })
        self.assertEqual(code, 200, imported)
        self.assertEqual(imported["changed"], 1)
        self.assertEqual(len(imports.read_matches()), 1)
        self.assertEqual(self.career(1)["goals"], 1)
        url = "/api/staff/dossier?" + urlencode({"team": "А", "source_id": "ffge"})
        self.assertEqual(self.http(url)[1]["leaders"][0]["name"], "Игрок 1")

        def offline(*args):
            args[-1].update(ok=False, error="HTTP 502")
            return []
        with (patch.object(server, "search_liga_source", side_effect=offline),
              patch.object(server, "search_ffge_source", side_effect=offline),
              patch.object(server, "search_ekabyte_source", side_effect=offline)):
            code, search = self.http("/api/search?" + urlencode({"q": "Игрок 1"}))
        self.assertEqual(code, 200)
        player, = search["results"]
        self.assertEqual(player["accounts"][0]["source_id"], "ffge")
        self.assertEqual(player["accounts"][0]["player_id"], "1")
        self.assertFalse(search["source_status"]["ffge"]["ok"])
        self.assertEqual(search["source_status"]["ffge"]["imported_count"], 1)

    def test_manual_homonym_selection_keeps_source_scoped_ids(self):
        profiles = [{"source_id": sid, "player_id": "42", "name": "Тестов Иван"}
                    for sid in ("ffge", "liga5x5")]
        code, merged = self.http("/api/merge_accounts", "POST", profiles)
        self.assertEqual(code, 200)
        self.assertEqual(merged["merged_player"]["merged_accounts_count"], 2)
        self.assertEqual(self.http("/api/merge_accounts", "POST", [profiles[0]] * 2)[0], 400)

    def test_legacy_favorites_and_static_boundary(self):
        fixture = {"name": "Локальный тест", "position": "ALA", "team": "Тест"}
        status, _ = self.http("/api/favorites", "POST", fixture)
        self.assertEqual(status, 200)
        self.assertEqual(self.http("/api/favorites")[1][0]["name"], fixture["name"])
        for path in ("/static/.env", "/static/futsal_scout.db", "/static/.git/config"):
            self.assertEqual(asyncio.run(asgi_request(path))[0], 404)
        self.assertEqual(asyncio.run(asgi_request("/static/app.js"))[0], 200)
        self.assertEqual(asyncio.run(asgi_request("/player_career.js"))[0], 200)


class ImportHttpTest(unittest.TestCase):
    url = "https://liga5x5.ru/tournament/12/calendar"
    canonical = "https://liga5x5.ru/tournament/12/calendar/"
    success = (object(), {"ok": True, "status_code": 200})

    def test_same_host_redirect_and_single_transient_retry(self):
        with (patch.object(server, "get_soup_with_status", side_effect=[
            (None, {"status_code": 301, "location": self.canonical}),
            (None, {"status_code": 502}), self.success
        ]) as get, patch.object(server.time, "sleep") as pause):
            self.assertEqual(server.fetch_import_page(self.url), self.success)
        self.assertEqual(get.call_args_list, [
            call(self.url, allow_redirects=False),
            call(self.canonical, allow_redirects=False),
            call(self.canonical, allow_redirects=False),
        ])
        pause.assert_called_once()

    def test_valid_host_redirect_to_unrelated_route_is_not_imported(self):
        for destination in ("/login", "/tournament/13/calendar", "/tournament/12/calendar?round_id=7"):
            redirect = {"status_code": 302, "location": destination}
            with self.subTest(destination=destination), patch.object(
                    server, "get_soup_with_status", return_value=(None, redirect)) as get:
                page, status = server.fetch_import_page(self.url)
                self.assertIsNone(page)
                self.assertTrue(status["route_changed"])
                get.assert_called_once()

    def test_no_request_to_external_destination_or_retry_on_restriction(self):
        for status in ({"status_code": 302, "location": "https://example.test"},
                       {"status_code": 302, "location": "http://liga5x5.ru"},
                       {"status_code": 429, "blocked": True}):
            with self.subTest(status=status), patch.object(server, "get_soup_with_status",
                                                           return_value=(None, status)) as get:
                self.assertEqual(server.fetch_import_page(self.url), (None, status))
                get.assert_called_once_with(self.url, allow_redirects=False)


if __name__ == "__main__":
    unittest.main()
