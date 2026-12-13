import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bs4 import BeautifulSoup

import db
import server
from card_generator import calculate_futsal_stats, render_player_card_png
from nagradion_public import PublicPageData, calendar_matches, catalog_entries, protocol_players


def soup(html):
    return BeautifulSoup(html, "html.parser")


def ffge_table(games_header="", games_cell=""):
    return soup(
        '<table><tr><th>#</th><th>Игрок</th><th>Команда</th><th>Поб</th>'
        '<th>Г</th><th>Пас</th><th>Г+П</th><th>6М</th><th>КК</th><th>ЖК</th>'
        + games_header + '</tr><tr><td>1</td><td><a href="/tournament1/player/42">'
        'Пример Иван</a></td><td>Команда А</td><td>0</td><td>33</td><td>4</td>'
        '<td>37</td><td>2</td><td>1</td><td>5</td>' + games_cell + '</tr></table>'
    )


def public_page(tree):
    nodes = []

    def add(value):
        index = len(nodes)
        nodes.append(None)
        if isinstance(value, dict):
            value = {key: add(item) for key, item in value.items()}
        elif isinstance(value, list):
            value = [add(item) for item in value]
        nodes[index] = value
        return index

    add(tree)
    return PublicPageData(soup('<script id="__NUXT_DATA__" type="application/json">'
                               + json.dumps(nodes) + '</script>'))


class PlayerSourcesTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.database = patch.object(db, "DB_PATH", str(Path(self.folder.name) / "scout.db"))
        self.database.start()
        self.addCleanup(self.database.stop)
        self.cache = patch.object(server, "_cache", {})
        self.cache.start()
        self.addCleanup(self.cache.stop)
        db.init_db()

    def test_missing_games_are_not_goals_or_wins(self):
        table = ffge_table()
        rows = server.parse_nagradion_table(table, "ffge", "1", "Футзал")
        result = server.aggregate_nagradion_player("ffge", rows)
        self.assertEqual((result["goals"], result["assists"], result["red_cards"]), (33, 4, 1))
        self.assertEqual(result["matches"], 0)
        self.assertFalse(result["matches_known"])
        self.assertIsNone(calculate_futsal_stats(None, 33, 4)["ovr"])
        self.assertTrue(render_player_card_png("Пример Иван", "Команда А", "ALA",
                                              calculate_futsal_stats(None, 33, 4)).startswith(b"\x89PNG"))

    def test_uses_verified_games_in_column_or_matching_profile(self):
        rows = server.parse_nagradion_table(ffge_table("<th>И</th>", "<td>12</td>"), "ffge", "1", "Футзал")
        self.assertEqual(rows[0]["matches"], 12)
        self.assertTrue(rows[0]["matches_known"])
        rows = server.parse_nagradion_table(ffge_table(), "ffge", "1", "Футзал")
        profile = {"match_counts": [("8", "Футзал", "Команда А", 41), ("1", "Футзал", "Команда А", 12)]}
        result = server.aggregate_nagradion_player("ffge", rows, profile)
        self.assertTrue(result["matches_known"])
        self.assertEqual((result["matches"], result["goals"]), (12, 33))

    def test_catalog_keeps_youth_and_small_sided_formats(self):
        page = soup('<table>'
                    '<tr><td>1</td><td>Первый дивизион</td><td>Футзал</td>'
                    '<td><a href="/tournament15/table">Таблица и статистика</a></td></tr>'
                    '<tr><td>2</td><td>Екабайт 8х8</td><td>Мини-футбол 8x8</td>'
                    '<td><a href="/tournament20">Екабайт 8х8</a></td></tr>'
                    '<tr><td>3</td><td>Футзал юноши</td><td>Футзал</td>'
                    '<td><a href="/tournament21">Футзал юноши</a></td></tr>'
                    '<tr><td>4</td><td>Чемпионат юниоров</td><td>Футбол 7×7</td>'
                    '<td><a href="/tournament22/table">Таблица</a></td></tr>'
                    '<tr><td>5</td><td>Кубок 6 на 6</td><td>Футбол</td>'
                    '<td><a href="/tournament23">Кубок 6 на 6</a></td></tr>'
                    '<tr><td>6</td><td>Кубок 11x11</td><td>Футбол</td>'
                    '<td><a href="/tournament24">Кубок 11x11</a></td></tr></table>')
        with patch.object(server, "get_soup_with_status", return_value=(page, {"ok": True})):
            tournaments, ok = server.get_nagradion_catalog("ffge")
        self.assertTrue(ok)
        self.assertEqual([tournament_id for tournament_id, _ in tournaments], ["15", "20", "21", "22", "23"])

    def test_partial_refresh_keeps_saved_tournament_rows(self):
        old_rows = server.parse_nagradion_table(ffge_table(), "ffge", "1", "Футзал")
        db.save_source_snapshot("ffge:tournaments:v1", "1", old_rows)
        with (patch.object(server, "get_nagradion_catalog", return_value=([("1", "Футзал"), ("2", "Футзал")], True)),
              patch.object(server, "get_soup_with_status", return_value=(soup("<h1>Ошибка</h1>"), {"ok": True})),
              patch.object(server, "_index_health", {}), patch.object(server, "_index_jobs", {})):
            server.refresh_nagradion_index("ffge")
            rows, health = server.read_nagradion_index("ffge")
        self.assertEqual(rows, old_rows)
        self.assertFalse(health["ok"])
        self.assertTrue(health["stale"])
        self.assertEqual(health["loaded_tournaments"], 1)
        self.assertEqual(health["total_tournaments"], 2)

    def test_tournament_archive_progress_is_retained_in_sqlite(self):
        catalog = [("46309", "Футзал"), ("1", "6х6"), ("2", "7х7"), ("3", "8х8")]
        with (patch.object(server, "get_nagradion_catalog", return_value=(catalog, True)),
              patch.object(server, "get_soup_with_status", return_value=(soup("<h1>Ошибка</h1>"), {"ok": True})) as fetch,
              patch.object(server, "_index_health", {})):
            server.refresh_nagradion_index("ffge")
            self.assertEqual(server._index_health["ffge"][0]["total_tournaments"], len(catalog))
            self.assertEqual(db.get_source_snapshot("ffge", "archive-progress-v3")[0], 2)
            fetch.reset_mock()
            server.refresh_nagradion_index("ffge")
            urls = [args.args[0] for args in fetch.call_args_list]
        self.assertIn("https://ffge.nagradion.ru/tournament3/player-stats", urls)
        self.assertNotIn("https://ffge.nagradion.ru/tournament1/player-stats", urls)

    def test_join_sport_photo_and_failed_update(self):
        page = soup('<img src="https://st.joinsport.io/player/1/photo/p.jpg">'
                    '<table><tr><th>Игрок</th><th>И (Игры)</th><th>Г (Голы)</th></tr>'
                    '<tr><td><a href="/player/42">Пример Иван</a></td><td>12</td><td>33</td></tr></table>')
        status = {}
        with patch.object(server, "get_soup_with_status", return_value=(page, {"ok": True})):
            first = server.search_liga_source("liga5x5", "Пример", status)
        self.assertEqual((first[0]["matches"], first[0]["total_pts"]), (12, 33))
        server._cache.clear()
        with (patch.object(server, "get_soup_with_status", return_value=(None, {"ok": False, "status_code": 503})),
              patch.object(server, "_cache_ttl", -1)):
            second = server.search_liga_source("liga5x5", "Пример", status)
        self.assertEqual(first, second)
        self.assertFalse(status["ok"])
        self.assertTrue(status["stale"])

    def test_profile_keeps_other_small_sided_formats_without_treating_m_as_games(self):
        data = {"sports": [
            {"columns": [{"label": "М", "key": "listed"}, {"label": "Г", "key": "score"}],
             "rows": [{"tournament": {"id": 1, "name": "Футзал"}, "stats": {"listed": 12, "score": 3}},
                      {"tournament": {"id": 2, "name": "Екабайт 8х8"}, "stats": {"listed": 12, "score": 5}},
                      {"tournament": {"id": 3, "name": "Футбол 11х11"}, "stats": {"listed": 12, "score": 70}}]}
        ]}
        page = soup("<script>renderComponent(node, 'PlayerStats', " + json.dumps(data) + ");</script>")
        with patch.object(server, "get_soup", return_value=page):
            profile = server.parse_nagradion_player_profile("42")
        self.assertFalse(profile["matches_known"])
        self.assertEqual(profile["goals"], 8)

    def test_homonyms_and_source_scoped_ids(self):
        accounts = [
            {"source_id": "ffge", "player_id": 42, "name": "Пример Иван Иванович",
             "goals": 6, "matches_known": False},
            {"source_id": "liga5x5", "player_id": 42, "name": "Иван Пример Иванович", "matches": 9, "goals": 4},
            {"source_id": "ligastart", "player_id": 42, "name": "Пример Иван Васильевич", "matches": 7, "goals": 2},
        ]
        results = server.group_player_accounts(accounts + [accounts[0]])
        self.assertEqual(len(results), 2)
        merged = next(player for player in results if len(player["accounts"]) == 2)
        self.assertEqual((merged["total_goals"], merged["total_matches"]), (10, 9))
        self.assertFalse(merged["matches_known"])

    def test_unique_short_names_merge_across_sources(self):
        accounts = [
            {"source_id": "ffge", "player_id": 42, "name": "Иван Орлов Иванович", "goals": 6},
            {"source_id": "liga5x5", "player_id": 42, "name": "Орлов Иван", "goals": 4},
            {"source_id": "ekabyte", "player_id": 7, "name": "Иван Орлов", "goals": 2},
        ]
        merged, = server.group_player_accounts(accounts)
        self.assertEqual(merged["total_goals"], 12)
        self.assertEqual(len(merged["accounts"]), 3)

    def test_ambiguous_short_name_remains_available_for_manual_merge(self):
        first = {"source_id": "ffge", "player_id": 42, "name": "Орлов Иван Иванович", "goals": 6}
        second = {"source_id": "ffge", "player_id": 52, "name": "Орлов Иван Васильевич", "goals": 7}
        short = {"source_id": "liga5x5", "player_id": 42, "name": "Иван Орлов", "goals": 4}
        results = server.group_player_accounts([first, second, short])
        self.assertEqual(len(results), 3)
        self.assertEqual({tuple(player["merge_name_key"]) for player in results}, {("иван", "орлов")})
        merged = server.merge_accounts_endpoint([first, short])["merged_player"]
        self.assertEqual(merged["total_goals"], 10)
        with self.assertRaises(server.HTTPException):
            server.merge_accounts_endpoint([first, second])

    def test_full_name_search_looks_for_short_profiles_without_hiding_ambiguity(self):
        accounts = [
            {"source_id": "ffge", "player_id": 42, "name": "Орлов Иван Иванович"},
            {"source_id": "ffge", "player_id": 52, "name": "Орлов Иван Васильевич"},
        ]
        short = {"source_id": "liga5x5", "player_id": 42, "name": "Иван Орлов"}

        def liga(source, query, status):
            self.assertEqual(query, "Орлов Иван")
            return [short] if source == "liga5x5" else []

        with (patch.object(server, "search_liga_source", side_effect=liga),
              patch.object(server, "search_ffge_source", return_value=accounts),
              patch.object(server, "search_ekabyte_source", return_value=[])):
            results, _ = server.search_all_sources_with_status("Орлов Иван Иванович")
        self.assertEqual({player["full_name"] for player in results}, {"Орлов Иван Иванович", "Иван Орлов"})
        self.assertTrue(all(player.get("merge_name_key") for player in results))

    def test_nuxt_calendar_excludes_unplayed_matches(self):
        base = {"tournamentId": 41, "publicDate": "2026-12-01T20:00:00"}
        data = public_page([
            {**base, "route": "/tournament41/match/5",
             "score": {"scores": [{"values": {"home": "2", "away": "1"}}]}},
            {**base, "route": "/tournament41/match/7", "score": {"scores": []}},
        ])
        self.assertEqual(calendar_matches(data, "41"), ["/tournament41/match/5"])
        self.assertIsNone(calendar_matches(data, "2"))

    def test_nuxt_tournament_plan_reads_unrendered_rows(self):
        data = public_page({"tour": {"name": "Чемпионат", "url": "/tournament41"},
                            "age": "Взрослые", "sport": "Футзал", "period": "2026/27"})
        self.assertEqual(list(catalog_entries(data)), [("41", "Чемпионат", "Футзал", "Взрослые")])

    def test_nuxt_protocol_counts_events_without_guessing_appearances_or_assists(self):
        player = {"playerId": 98, "fullName": "Пример Иван Иванович",
                  "events": [{"type": "goals", "count": 2}, {"type": "yellows"}]}
        lineup = [{"type": "main", "players": [player]}, {"type": "dropdown", "players": [player]}]
        data = public_page({"tournament": {}, "teams": {"home": {"name": "А", "lineup": lineup},
                                                        "away": {"name": "Б", "lineup": []}}})
        rows = protocol_players(data)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["protocol_matches"], rows[0]["goals"], rows[0]["yellow_cards"]), (1, 2, 1))
        self.assertFalse(rows[0]["matches_known"])
        self.assertFalse(rows[0]["assists_known"])
        self.assertIsNone(calculate_futsal_stats(12, 33, None)["ovr"])


if __name__ == "__main__":
    unittest.main()
