"""Cross-feature regression with real SQLite and an in-process local HTTP client."""
import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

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

    def test_legacy_favorites_and_static_boundary(self):
        fixture = {"name": "Локальный тест", "position": "ALA", "team": "Тест"}
        status, _ = self.http("/api/favorites", "POST", fixture)
        self.assertEqual(status, 200)
        self.assertEqual(self.http("/api/favorites")[1][0]["name"], fixture["name"])
        for path in ("/static/.env", "/static/futsal_scout.db", "/static/.git/config"):
            self.assertEqual(asyncio.run(asgi_request(path))[0], 404)
        self.assertEqual(asyncio.run(asgi_request("/static/app.js"))[0], 200)
        self.assertEqual(asyncio.run(asgi_request("/player_career.js"))[0], 200)


if __name__ == "__main__":
    unittest.main()
