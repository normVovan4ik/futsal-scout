"""No scraper/network dependency. Exercise the projection against local revisions."""
import json
import sqlite3
import unittest
from unittest.mock import patch

from fastapi import FastAPI, HTTPException

from career_sources import read_career_summaries
from player_career import METRICS, build_career, register


SOURCES = {
    "ffge": {"name": "ФФГЕ", "base_url": "https://ffge.nagradion.ru"},
    "ekabyte": {"name": "Екабайт", "base_url": "https://xn--80aacoxc4d.xn--p1ai"},
    "liga5x5": {"name": "Лига 5×5", "base_url": "https://liga5x5.ru"},
    "ligastart": {"name": "Лига Старт", "base_url": "https://ligastart.ru"},
}
A = {"source_id": "ffge", "player_id": 44, "name": "Крылов Лев"}
B = {"source_id": "ekabyte", "account_id": "55", "name": "Крылов Лев Никитич"}


def protocol(src, tid, mid, pid, *, season="2025/26", fmt="5х5", team="Орбита", **fields):
    return {
        "source_id": src, "tournament_id": tid, "match_id": mid, "season": season,
        "tournament_name": "Юноши U16 · " + fmt, "format": fmt,
        "protocol_url": f"{SOURCES[src]['base_url']}/tournament{tid}/match/{mid}",
        "players": [{"player_id": pid, "name": "Крылов Лев", "team": team,
                     "played": True, "in_protocol": True, "goals": 1, **fields}],
    }


def summary(**fields):
    return {**A, "tournament_id": "10", "tournament_name": "Детский турнир 6 на 6",
            "season": "2024/25", "team": "Спутник", "source_url": "https://ffge.nagradion.ru/tournament10",
            "detail": "summary", "goals": 3, **fields}


def project(matches=(), summaries=(), accounts=(A, B), **filters):
    return build_career(accounts, matches, summaries, sources=SOURCES, **filters)


class CareerTest(unittest.TestCase):
    def setUp(self):
        self.games = [
            protocol("ffge", 9, 20, "44", goals=2, assists=1),
            protocol("ekabyte", "3", 9, 55, fmt="7x7", team="Заря", played=None,
                     goals=0, assists_known=False, assists=0),
            protocol("ekabyte", "7", 10, 55, season="2024/25", fmt="8×8", team="Заря", goals=3),
        ]

    def test_filters_and_traceable_summaries(self):
        rows = [summary(matches=4)]
        result = project(self.games, rows)
        self.assertEqual(result["totals"]["matches"], 6)
        self.assertEqual(result["totals"]["protocol_matches"], 3)
        self.assertEqual(result["totals"]["goals"], 8)
        self.assertEqual(result["totals"]["assists"], 1)
        self.assertIn("assists", result["partial"])
        self.assertIsNone(result["totals"]["yellow_cards"])
        self.assertIn("matches", result["partial"])
        self.assertEqual(result["options"]["formats"], ["5×5", "6×6", "7×7", "8×8"])
        self.assertEqual(result["options"]["seasons"], ["2025/26", "2024/25"])
        self.assertEqual(project(self.games, rows, season="2024/25")["totals"]["goals"], 6)
        self.assertEqual(project(self.games, rows, source_id="ffge")["totals"]["goals"], 5)
        youth = project(self.games, rows, game_format="6x6")
        self.assertEqual(youth["totals"]["goals"], 3)
        self.assertEqual(youth["groups"][0]["team"], "Спутник")
        self.assertEqual(youth["items"][0]["detail"], "summary")
        self.assertIsNone(youth["totals"]["protocol_matches"])
        for key in METRICS:
            included = [item for item in result["items"]
                        if key not in item["excluded"] and item["values"][key] is not None]
            total = sum(item["values"][key] for item in included) if included else None
            self.assertEqual(total, result["totals"][key])
            for item in included:
                self.assertTrue(any(r["source_url"] and key in r["fields"] for r in item["references"]))

    def test_same_names_do_not_infer_identity_or_participation(self):
        games = self.games + [protocol("ffge", 9, 22, 45, goals=40),
                              protocol("ekabyte", 9, 20, 44, goals=20)]
        self.assertEqual(project(games)["totals"]["goals"], 5)
        self.assertEqual(project(games, accounts=(A, A))["totals"]["goals"], 2)
        one = project(games, accounts=(A, {**B, "confirmed": False}))
        self.assertEqual(one["account_count"], 1)
        self.assertEqual(one["totals"]["goals"], 2)
        unknown = project(games, game_format="7 на 7")["totals"]
        self.assertIsNone(unknown["matches"])
        self.assertIsNone(unknown["assists"])
        self.assertEqual((unknown["protocol_matches"], unknown["goals"]), (1, 0))
        self.assertEqual(project([protocol("ffge", 9, 50, 44, played=False)])["totals"]["matches"], 0)

    def test_source_and_tournament_namespaces_and_confirmed_links(self):
        home = {**self.games[0], "updated_at": 30, "canonical_match_id": "ok-12"}
        away = {**protocol("ekabyte", 9, 20, 55, goals=9, yellow_cards=1), "updated_at": 25}
        self.assertEqual(project([home, away])["totals"]["goals"], 11)
        self.assertEqual(project([home, {**home, "tournament_id": "4", "canonical_match_id": None}])
                         ["totals"]["goals"], 4)
        away["canonical_match_id"] = "ok-12"
        result = project([away, home])
        self.assertEqual(result["totals"]["goals"], 2)
        self.assertEqual(result["totals"]["yellow_cards"], 1)
        self.assertEqual(result["totals"]["protocol_matches"], 1)
        self.assertEqual(result["duplicates"], 1)
        self.assertEqual(len(result["items"][0]["references"]), 2)
        self.assertEqual(project([away, home], source_id="ekabyte")["totals"]["goals"], 9)

    def test_rollup_does_not_repeat_or_override_match_goals(self):
        game = protocol("ffge", 10, 3, 44, goals=0, played=None, team="Спутник",
                        season="2024/25", fmt="6×6", assists=None)
        rows = [summary(matches=4, assists=0, assists_known=False),
                summary(matches=4, assists=0, assists_known=False),
                summary(detail="account", goals=700, matches=40)]
        result = project([game, game], rows)
        self.assertEqual(result["totals"]["goals"], 0)
        self.assertEqual(result["totals"]["matches"], 4)
        self.assertEqual(result["totals"]["protocol_matches"], 1)
        self.assertIsNone(result["totals"]["assists"])
        self.assertEqual(result["duplicates"], 1)

    def test_confirmed_link_prevents_counting_mirrored_rollups_twice(self):
        first = {**protocol("ffge", 10, 1, 44, team="Спутник", played=None),
                 "canonical_match_id": "cup17"}
        second = {**protocol("ekabyte", 20, 1, 55, team="Спутник", played=None),
                  "canonical_match_id": "cup17"}
        summaries = [summary(matches=1), {**summary(matches=1), "source_id": "ekabyte",
                                          "tournament_id": "20", "player_id": 55}]
        result = project([first, second], summaries)
        self.assertEqual(result["totals"]["matches"], 1)
        self.assertEqual(result["totals"]["goals"], 1)
        self.assertEqual(result["totals"]["protocol_matches"], 1)
        self.assertEqual(len(result["items"]), 3)  # Two attributed rollups retained.
        self.assertEqual(project([first, second], summaries, source_id="ekabyte")["totals"]["matches"], 1)
        json.dumps(result)

    def test_rechecked_mirror_wins_over_older_snapshot(self):
        old = {**self.games[0], "canonical_match_id": "cup17", "last_success": 101, "stale": True}
        corrected = {**protocol("ekabyte", 13, 9, 55, goals=0), "canonical_match_id": "cup17",
                     "last_success": 102}
        result = project([old, corrected])
        self.assertEqual(result["totals"]["goals"], 0)
        self.assertEqual(result["items"][0]["source_id"], "ekabyte")
        self.assertTrue(project([old])["items"][0]["stale"])

    def test_local_revision_and_confirmed_alias_are_one_match(self):
        old = {**self.games[0], "updated_at": "2026-02-01T08:14:53Z"}
        new = {**protocol("ffge", 9, 20, 44, goals=0), "updated_at": "2026-02-02T10:00:00Z",
               "canonical_match_id": "confirmed"}
        alias = {**protocol("ekabyte", 21, 12, 55, goals=2), "canonical_match_id": "confirmed"}
        result = project([old, new, alias])
        self.assertEqual((result["totals"]["matches"], result["totals"]["goals"]), (1, 0))
        self.assertEqual(result["duplicates"], 2)
        self.assertEqual(len(result["items"][0]["references"]), 3)

    def test_url_only_profiles_are_scoped_and_links_sanitized(self):
        valid = {"source_id": "ffge", "player_url": "https://ffge.nagradion.ru/tournament9/player/44?tab=1"}
        self.assertEqual(project(self.games, accounts=(valid,))["totals"]["goals"], 2)
        for bad in ("https://ffge.nagradion.ru.evil.test/player/44", "javascript:alert(1)",
                    "https://ffge.nagradion.ru/tournament9/match/44"):
            self.assertFalse(project(self.games, accounts=({**valid, "player_url": bad},))["items"])
        sanitized = project([{**self.games[0], "protocol_url": "javascript:alert(1)"}])
        self.assertEqual(sanitized["items"][0]["source_url"], "https://ffge.nagradion.ru/player/44")

    def test_youth_category_is_not_a_season_and_league_brand_is_not_a_format(self):
        youth = summary(tournament_name="Юноши 2012/13 г.р. · 6*6", season=None, format=None)
        event, = project(summaries=[youth])["items"]
        self.assertIsNone(event["season"])
        self.assertEqual(event["format"], "6×6")
        event, = project(summaries=[{**youth, "tournament_name": "2013 г.р. · Сезон 2026/27"}])["items"]
        self.assertEqual(event["season"], "2026/27")
        profile = {"source_id": "liga5x5", "player_id": 44}
        row = {**profile, "detail": "club", "matches": 1}
        event, = project(summaries=[row], accounts=[profile])["items"]
        self.assertIsNone(event["format"])
        self.assertEqual(project(summaries=[{**row, "format": "7v7"}],
                                 accounts=[profile])["items"][0]["format"], "7×7")

    def test_no_fabricated_season_or_format(self):
        result = project(summaries=[summary(tournament_name="Кубок", season=None, format=None)],
                         game_format="__unknown__", season="__unknown__")
        self.assertEqual(result["groups"][0]["season"], None)
        self.assertEqual(result["totals"]["goals"], 3)
        self.assertTrue(all(v is None for v in project(self.games, season="1978")["totals"].values()))

    def test_bare_account_no_history_vs_published_zero_and_linked_local_stats(self):
        # Supplying an ID must not create an empty pseudo-season. Preserve an
        # explicit published zero, even if an old club table used placeholders.
        bare = {"source_id": "ligastart", "account_id": 44, "name": "Крылов Лев"}
        with patch.dict("sys.modules", {"db": type("EmptyStore", (), {"get_source_snapshot": staticmethod(lambda *_: None)})}):
            self.assertEqual(read_career_summaries([bare], SOURCES), [])
            self.assertEqual(read_career_summaries([{**bare, "goals": 0}], SOURCES), [])
            live = {**bare, "career_stats": {"goals": 0}, "protocol_matches": 1,
                    "teams": [{"team_name": "Клуб", "goals": 0}]}
            summary, = read_career_summaries([live], SOURCES)
            self.assertEqual(summary["goals"], 0)
            self.assertIsNone(summary["assists"])
            local = {**bare, "imported_only": True, "protocol_matches": 1, "goals": 7,
                     "teams": [{"team_name": "Клуб", "goals": 7}]}
            self.assertEqual(read_career_summaries([local], SOURCES), [])

    def test_failed_public_request_vs_empty_and_latest_good_in_career(self):
        app = FastAPI()
        statuses = [{"source_id": "ffge", "name": "ФФГЕ", "loaded": 0},
                    {"source_id": "ekabyte", "name": "Екабайт", "catalog_status": "request_error",
                     "catalog_detail": "HTTP 502", "catalog_checked_at": 9}]
        games = []
        register(app, read_matches=lambda: games, read_summaries=lambda _: [], sources=SOURCES,
                 read_diagnostics=lambda: {"sources": statuses})
        endpoint = next(r.endpoint for r in app.routes if r.path == "/api/career")
        payload = {"accounts": [A, {**B, "verified": False}]}
        empty = endpoint(payload)
        self.assertEqual((empty["items"], empty["import_warnings"]), ([], []))
        statuses[0]["tournaments"] = [{"status": "ok", "matches": [
            {"status": "request_error", "detail": "HTTP 502", "checked_at": 3},
            {"status": "pending"}, {"status": "unpublished"}]}]
        failed = endpoint(payload)
        warning, = failed["import_warnings"]
        self.assertEqual((warning["source_id"], warning["pending"], warning["unpublished"]), ("ffge", 1, 1))
        self.assertIn("502", warning["reason"])
        self.assertIsNone(failed["totals"]["goals"])
        games.append({**self.games[0], "last_success": 1, "stale": True, "import_status": "request_error"})
        stale = endpoint(payload)
        self.assertEqual(stale["totals"]["goals"], 2)
        self.assertEqual(stale["items"][0]["import_status"], "request_error")
        statuses[0]["tournaments"] = []
        self.assertEqual(endpoint(payload)["import_warnings"], [])

    def test_overlapping_season_spelling_and_club_spacing_do_not_double_count(self):
        game = protocol("ffge", 10, 3, 44, goals=1, played=True, team="Орёл  67",
                        season="2025/26", fmt="6×6")
        club = summary(detail="club", season="25/26", team="ОРЕЛ 67", goals=23,
                       tournament_id=None, format="6×6")
        other = {**club, "season": "2024/25", "goals": 7}
        result = project([game], [club, other])
        self.assertEqual(result["totals"]["goals"], 8)
        self.assertEqual(result["options"]["seasons"], ["2025/26", "2024/25"])
        self.assertEqual(project([game], [club], season="25/26")["totals"]["goals"], 1)
        self.assertEqual(project([game], [club], season="2025/26")["totals"]["goals"], 1)
        self.assertEqual(project([game], [{**club, "format": "8×8"}])["totals"]["goals"], 24)
        self.assertEqual(result["items"][0]["values"]["goals"], 23)  # attributed, excluded

    def test_partial_profile_supplies_only_published_fields_with_their_original_links(self):
        table_url = SOURCES["ffge"]["base_url"] + "/tournament10/player/44"
        player_url = SOURCES["ffge"]["base_url"] + "/player/44"
        table = {"player_id": 44, "team": "Спутник", "player_url": table_url,
                 "division": "Футзал 2025/26", "career_stats": {"goals": 0, "assists": 1}}
        profile = {"tournament_id": "10", "tournament_name": "Футзал 2025/26", "team": "Спутник",
                   "source_url": player_url, "goals": None, "assists": 0, "matches": 7}

        class Store:
            @staticmethod
            def get_source_snapshots(_):
                return {"10": ([table], 10)}

            @staticmethod
            def get_source_snapshot(*_):
                return {"profile": {"career_rows": [profile]}}, 20

        with patch.dict("sys.modules", {"db": Store}):
            rows = read_career_summaries([A], SOURCES)
        result = project(summaries=rows)
        self.assertEqual([result["totals"][k] for k in ("matches", "goals", "assists")], [7, 0, 0])
        item, = result["items"]
        refs = {ref["source_url"]: ref["fields"] for ref in item["references"]}
        self.assertEqual(refs[table_url], ["goals"])
        self.assertEqual(refs[player_url], ["matches", "assists"])

    def test_projected_card_is_not_a_second_summary_and_identity_is_checked(self):
        original = {"source_id": "ligastart", "player_id": "44", "career_stats": {"goals": 3, "assists": 0}}
        card = {**original, "career_source_account": original, "career_contains_protocol_rows": True,
                "career_stats": {"goals": 1000}, "teams": [{"team_name": "Итого", "goals": 1000}]}
        with patch.dict("sys.modules", {"db": type("EmptyStore", (), {"get_source_snapshot": staticmethod(lambda *_: None)})}):
            row, = read_career_summaries([card], SOURCES)
            self.assertEqual((row["goals"], row["assists"]), (3, 0))
            for mismatched in ({"player_id": 45}, {"source_id": "ffge"}, {"verified": False}):
                wrong = {**card, "career_source_account": {**original, **mismatched}}
                self.assertEqual(read_career_summaries([wrong], SOURCES), [])

    def test_api_reads_current_revision_for_both_players(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE protocol (id TEXT PRIMARY KEY, payload TEXT)")
        row = self.games[0]
        row["players"].append({**row["players"][0], "player_id": "77", "goals": 0})

        def store():
            db.execute("INSERT OR REPLACE INTO protocol VALUES (?, ?)", ("9/20", json.dumps(row)))

        app = FastAPI()
        register(app, read_matches=lambda: [json.loads(r[0]) for r in db.execute("SELECT payload FROM protocol")],
                 read_summaries=lambda accounts: [], sources=SOURCES)
        endpoint = next(r.endpoint for r in app.routes if r.path == "/api/career")

        def goals(pid):
            return endpoint({"accounts": [{**A, "player_id": pid}]})["totals"]["goals"]

        store()
        self.assertEqual((goals(44), goals(77)), (2, 0))
        row["players"][0]["goals"], row["players"][1]["goals"] = 1, 1
        store()
        store()
        self.assertEqual((goals(44), goals(77)), (1, 1))
        with self.assertRaises(HTTPException):
            endpoint({"accounts": [{"name": "Крылов Лев", "source_id": "ffge"}]})


if __name__ == "__main__":
    unittest.main()
