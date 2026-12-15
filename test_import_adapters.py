"""Offline regression samples reduced from public calendar and protocol markup."""

import json
import unittest

from bs4 import BeautifulSoup

from import_adapters import (catalog, details, league_url, merge_events, parse_calendar,
                             parse_protocol, supplemental_events_url)


def page(markup):
    return BeautifulSoup(markup, "html.parser")


def nuxt(tree):
    nodes = []

    def add(item):
        key = len(nodes)
        nodes.append(None)
        if isinstance(item, dict):
            item = {name: add(value) for name, value in item.items()}
        elif isinstance(item, list):
            item = [add(value) for value in item]
        nodes[key] = item
        return key

    add(tree)
    return page('<script id="__NUXT_DATA__" type="application/json">' + json.dumps(nodes) + '</script>')


class PublicImportAdapterTests(unittest.TestCase):
    def test_shell_without_public_records_is_not_empty_success(self):
        for source in ("ffge", "ekabyte", "ligastart", "liga5x5"):
            shell = page('<html><div id="app"></div><script src="/app.js"></script></html>')
            self.assertEqual(catalog(source, shell), {})
            self.assertIsNone(parse_calendar(source, "12", shell))
            self.assertIsNone(parse_protocol(source, shell))
            self.assertEqual(parse_protocol(source, page("<p>Игроки на матч не заявлены</p>")),
                             {"unpublished": True})

    def test_future_and_finished_fixtures_are_distinct_even_with_a_duplicate_widget(self):
        games = page("""
            <li class="blk-tcalendar__item"><a href="/match/32">- : -</a></li>
            <li class="blk-tcalendar__item"><a href="/match/35">21:30</a></li>
            <aside><a href="/match/32">0 - 1</a></aside>""")
        meta = {}
        self.assertEqual(parse_calendar("ligastart", "12", games, meta=meta), [])
        self.assertEqual(meta, {"future": 2, "round_urls": []})
        row = {"route": "/tournament12/match/54", "tournamentId": 12, "score": {"scores": []}}
        finished = {**row, "route": "/tournament12/match/55",
                    "score": {"scores": [{"values": {"home": 0, "away": 0}}]}}
        result = parse_calendar("ffge", 12, nuxt([row, row, finished, finished]), meta=meta)
        self.assertEqual(meta["future"], 1)
        self.assertEqual([item["match_id"] for item in result], ["55"])
        self.assertEqual(result[0]["home_score"], 0)

    def test_only_other_same_league_rounds_of_this_tournament_are_offered(self):
        games = page("""
            <ul class="blk-tcalendar__rounds-options">
              <li class="blk-tcalendar__rounds-option--active">
                <a href="/tournament/12/calendar?round_id=7&type=dates">А</a></li>
              <li><a href="/tournament/12/calendar?round_id=8&type=dates">Б</a></li>
              <li><a href="/tournament/12/calendar?type=tours&round_id=8">Б</a></li>
              <li><a href="/tournament/12/calendar?round_id=o">В</a></li>
              <li><a href="/tournament/14/calendar?round_id=9">Г</a></li>
              <li><a href="https://other.invalid/tournament/12/calendar?round_id=11">Д</a></li>
            </ul><a href="/match/31">4 - 2</a>""")
        meta = {}
        parse_calendar("ligastart", 12, games, meta=meta)
        self.assertEqual(meta["round_urls"], [league_url("ligastart", 12) + "?round_id=8&type=dates"])

    def test_group_dates_use_the_tournament_period_not_today_or_the_age(self):
        block = """
            <h2 class="blk-tournamentheader__title">Футзал | Дети 12-13 г.р.</h2>
            <span class="blk-tournamentheader__info-dates">28 сентября 2026 - 01 мая 2027</span>
            <div class="blk-tcalendar__unit">
              <b class="blk-tcalendar__head-text">4 октября, воскресенье</b>
              <li class="blk-tcalendar__item"><a href="/match/1">5 - 4</a></li>
            </div>
            <div class="blk-tcalendar__unit">
              <b class="blk-tcalendar__head-text">1 февраля, понедельник</b>
              <li class="blk-tcalendar__item"><a href="/match/2">4 - 1</a></li>
            </div>"""
        results = parse_calendar("ligastart", 12, page(block))
        self.assertEqual([row["date"] for row in results], ["2026-10-04", "2027-02-01"])
        self.assertEqual(results[0]["season"], "2026/27")
        self.assertEqual(results[0]["format"], "5×5")
        self.assertIsNone(details("Лига 5×5 · 14/15")["season"])
        self.assertEqual(details("Юноши 2015-2016 г.р. сезон 2026/2027")["season"], "2026/2027")
        self.assertIsNone(parse_calendar("ligastart", 12, page(block.replace("2026", "2025")))[0]["date"])

    def test_catalog_uses_the_sport_column_and_does_not_turn_nine_into_five(self):
        entries = [{"tour": {"name": "Дети 12/13", "url": f"/tournament{n}"},
                    "age": "U-14", "sport": f"Мини-футбол {n}x{n}", "period": "26/27"}
                   for n in range(5, 10)]
        titles = catalog("ekabyte", nuxt(entries))
        self.assertEqual({tid: details(title)["format"] for tid, title in titles.items()},
                         {str(n): f"{n}×{n}" for n in range(5, 9)})
        self.assertEqual(catalog("ffge", page("""
            <table><tr><td>1</td><td>Юноши</td><td>7 на 7</td>
            <td><a href="/tournament12/table">Таблица</a></td></tr></table>""")),
            {"12": "Юноши · 7×7"})
        archive = page("""<a href="/tournament/11/tables"><p class="blk-tarchive__title">Лига</p>
                        <span>02 апр. 2026 - 31 авг. 2026 14 команд Завершён</span></a>""")
        self.assertEqual(catalog("ligastart", archive), {"11": "Лига"})

    def test_protocol_reads_team_name_separately_and_sibling_event_counts_once(self):
        roster = page("""
          <div class="protocol__unit">
            <a class="protocol__team">Хозяева</a>
            <ul><li class="protocol__item">
              <a href="/player/5"><span class="protocol__name">Иван Примеров</span>
                <span class="protocol__captain">(К)</span><span class="protocol__role">Нп</span></a>
              <ul class="protocol__events">
                <li class="protocol__event" title="Гол"></li><li class="protocol__event-number">x3</li>
                <li class="protocol__event" title="Ассистент"></li><li class="protocol__event-number">х2</li>
                <li class="protocol__event" title="Жёлтая карточка"></li>
              </ul>
            </li><li class="protocol__item"><a href="/player/6">Примеров Пётр</a></li></ul>
          </div>""")
        scorer, registered = parse_protocol("ligastart", roster)["players"]
        self.assertEqual((scorer["name"], scorer["team"]), ("Иван Примеров", "Хозяева"))
        self.assertEqual((scorer["goals"], scorer["assists"], scorer["yellow_cards"]), (3, 2, 1))
        self.assertTrue(scorer["played"])
        self.assertTrue(registered["in_protocol"])
        self.assertIsNone(registered["played"])
        self.assertIsNone(registered.get("goals"))

    def test_supplement_only_follows_an_explicit_same_match_events_tab(self):
        data = {"home_score": 0, "away_score": 2, "players": [{"goals": 1}]}
        roster = page('<a href="?active=events">События</a>')
        self.assertEqual(supplemental_events_url("liga5x5", 12, 3, roster, data),
                         "https://liga5x5.ru/match/3?active=events")
        for href in ("/match/4?active=events", "https://other.invalid/match/3?active=events",
                     "/match/3?active=events&user=private"):
            self.assertIsNone(supplemental_events_url("liga5x5", 12, 3, page(f'<a href="{href}"></a>'), data))
        self.assertIsNone(supplemental_events_url("liga5x5", 12, 3, roster, {**data, "away_score": 1}))
        self.assertIsNone(supplemental_events_url("ffge", 12, 3, roster, data))

    def test_timeline_can_confirm_missing_scorer_without_inventing_a_roster_entry(self):
        def goal(pid):
            return f"""
              <li class="timeline__item"><div class="timeline__event"></div>
               <div class="timeline__event"><i class="timeline__icon" title="Гол"></i>
                <a class="timeline__name" href="/player/{pid}">Игрок {pid}</a>
                <a class="timeline__text" href="/player/9">Ассистент</a>
               </div></li>"""

        data = {"match_id": "3", "home_score": 0, "away_score": 2, "home_team": "А", "away_team": "Б",
                "players": [{"player_id": "1", "team": "Б", "in_protocol": True, "goals": 1}]}
        markup = '<a class="blk-matchheader__score-list" href="/match/3"></a>' + goal(1) + goal(2)
        result = merge_events("liga5x5", data, page(markup))
        registered, scorer = result["players"]
        self.assertEqual(len(data["players"]), 1)
        self.assertEqual((registered["goals"], scorer["goals"]), (1, 1))
        self.assertEqual((scorer["player_id"], scorer["team"]), ("2", "Б"))
        self.assertFalse(scorer["in_protocol"])
        self.assertTrue(scorer["played"])
        self.assertIsNone(scorer.get("assists"))
        for changed in (markup.replace("Гол", "Автогол", 1),
                        markup.replace("/match/3", "/match/5"),
                        markup.replace("/player/2", "https://other.invalid/player/2"),
                        markup.replace("/player/1", "/player/4")):
            self.assertIsNone(merge_events("liga5x5", data, page(changed)))
        self.assertIsNone(merge_events("liga5x5", {**data, "home_score": 1, "away_score": 1}, page(markup)))

    def test_catalog_ignores_menu_shell_and_uses_full_archive_heading(self):
        nav = '<nav><a href="/tournament/11/tables">Футзал Дети</a></nav>'
        archive = """<a href="/tournament/11/tables">
            <p class="blk-tarchive__title">Лига | Футзал Дети 12-13 г.р.</p></a>"""
        self.assertEqual(catalog("ligastart", page(nav)), {})
        self.assertEqual(catalog("ligastart", page(nav + archive)), {"11": "Лига | Футзал Дети 12-13 г.р."})

    def test_valid_empty_tables_are_not_shells_or_unpublished_matches(self):
        def table(kind, columns, rows=""):
            return page(f'<table class="{kind}"><thead><tr>'
                        + "".join(f"<th>{key}</th>" for key in columns)
                        + f"</tr></thead><tbody>{rows}</tbody></table>")
        meta = {}
        self.assertEqual(catalog("ligastart", table("tournaments", ["Турнир", "Сезон"]), meta=meta), {})
        self.assertTrue(meta["empty"])
        self.assertEqual(parse_calendar("ffge", "12", table("calendar", ["Дата", "Счёт"])), [])
        self.assertEqual(parse_protocol("liga5x5", table("protocol", ["Игрок", "Команда"])), {"empty": True})
        self.assertIsNone(parse_protocol("liga5x5", table("protocol", ["Игрок", "Команда"],
                                                          "<tr><td>Другая разметка</td></tr>")))
        self.assertIsNone(parse_calendar("ligastart", "12", table("calendar", ["Дата", "Счёт"],
                                                                  "<tr><td>Другое поле</td></tr>")))
        self.assertIsNone(parse_protocol("ligastart", table("stats", ["Игрок", "И", "Г"])))
        self.assertIsNone(parse_calendar("ffge", "12", page("<aside>Матчей пока нет</aside>")))
        self.assertIsNone(parse_protocol("ffge", page("<aside>Протокол пока не опубликован</aside>")))

    def test_fixture_clock_inside_score_cell_is_not_a_played_match(self):
        markup = """<li class="blk-tcalendar__item js-tcal-game">
            <a href="/match/123" class="blk-tcalendar__score">
              <span class="blk-tcalendar__score-main">21:30</span></a></li>
            <li class="blk-tcalendar__item js-tcal-game">
            <a href="/match/124" class="blk-tcalendar__score">
              <span class="blk-tcalendar__score-main">0 - 0</span></a></li>
            <li class="blk-tcalendar__item js-tcal-game js-tcal-played">
            <a href="/match/125" class="blk-tcalendar__score">
              <span class="blk-tcalendar__score-main">0 - 0</span></a></li>"""
        meta = {}
        games = parse_calendar("ligastart", "11", page(markup), meta=meta)
        self.assertEqual([g["match_id"] for g in games], ["125"])
        self.assertEqual(meta["future"], 2)

    def test_calendar_does_not_harvest_other_tournament_or_match_widgets(self):
        other = """<a class="blk-tcalendar__tabs-text" href="/tournament/81/calendar?type=dates">Дата</a>
            <a href="/match/72">5 - 0</a>"""
        self.assertIsNone(parse_calendar("ligastart", "11", page(other)))
        self.assertIsNone(parse_calendar("ffge", "11", page(
            '<link rel="canonical" href="/tournament11/match/18">'
            '<a href="/tournament11/match/12">5 - 0</a>')))

    def test_protocol_recheck_uses_joinsport_game_score_and_checks_identity(self):
        markup = """<a class="blk-matchheader__score-list" href="/match/88">
            <div class="blk-matchheader__score-item">3</div>
            <div class="blk-matchheader__score-item blk-matchheader__score-item-middle"></div>
            <div class="blk-matchheader__score-item">0</div></a>
            <a class="blk-matchheader__tournament" href="/tournament/71">Кубок</a>
            <div class="protocol__unit"><li><a href="/player/6">А Б</a></li></div>"""
        result = parse_protocol("liga5x5", page(markup), match_id=88, tournament_id=71)
        self.assertEqual((result["home_score"], result["away_score"]), (3, 0))
        self.assertIsNone(parse_protocol("liga5x5", page(markup), match_id=89, tournament_id=71))
        self.assertIsNone(parse_protocol("liga5x5", page(markup), match_id=88, tournament_id=72))

    def test_nuxt_header_score_and_assists_from_same_match_not_widget(self):
        def team(number, *players):
            return {"id": number, "name": f"Клуб {number}", "lineup": [{"players": list(players)}]}

        def player(number, events):
            return {"playerId": number, "fullName": f"Игрок {number}", "events": events}

        sides = {"home": team(2, player(8, [{"type": "goals"}]), player(9, [])),
                 "away": team(3, player(10, []))}
        goal = {"icon": "goal", "team": "home", "author": {"playerId": 8},
                "assistants": [{"playerId": 9}, {"playerId": 9}, {"playerId": 10}],
                "scores": {"home": 1, "away": 0}}
        scores = [{"type": "penalties", "values": {"home": 7, "away": 8}},
                  {"type": "main", "id": 12, "values": {"home": 1, "away": 0}}]
        info = {"info": {"status": "end"}, "score": scores, "teams": sides}
        record = {"tournament": {"id": 41}, "teams": sides}
        timeline = {"teams": sides, "timeline": [], "events": [goal]}
        other = {"teams": {"home": team(54), "away": team(89)}, "timeline": [], "events": [goal]}
        sample = nuxt([record, info, other, timeline, timeline])
        result = parse_protocol("ffge", sample, tournament_id=41, match_id=12)
        self.assertEqual((result["home_score"], result["away_score"]), (1, 0))
        scorer, passer, rival = result["players"]
        self.assertEqual(passer["assists"], 1)
        self.assertTrue(passer["played"])
        self.assertIsNone(scorer["assists"])
        self.assertIsNone(rival["assists"])
        self.assertIsNone(parse_protocol("ffge", sample, tournament_id=41, match_id=13))
        self.assertIsNone(parse_protocol("ffge", sample, tournament_id=42, match_id=12))
        self.assertIsNone(parse_protocol("ffge", nuxt([record, info, other]))["players"][1]["assists"])
        sides["home"]["lineup"][0]["players"][1]["events"] = [{"type": "assists", "count": 1}]
        richer = parse_protocol("ffge", nuxt([record, info, timeline]))
        self.assertEqual(richer["players"][1]["assists"], 1)

    def test_nuxt_empty_lineups_distinct_from_missing_or_malformed(self):
        team = {"lineup": [{"players": []}]}
        self.assertEqual(parse_protocol("ffge", nuxt({"tournament": {}, "teams": {
            "home": team, "away": team}})), {"empty": True})
        for malformed in ({"lineup": None}, {"lineup": [{"players": [{"newId": 8}]}]}, {}):
            self.assertIsNone(parse_protocol("ffge", nuxt({"tournament": {}, "teams": {
                "home": malformed, "away": team}})))

    def test_table_keeps_real_zero_unknown_and_played_separate(self):
        block = """<table class="protocol"><tr><th>Игрок</th><th>Г</th><th>Мин</th></tr>
            <tr><td><a href="/player/11">Тест А</a></td><td>0</td><td>0</td></tr>
            <tr><td><a href="/player/12">Тест Б</a></td><td>—</td><td>—</td></tr>
            <tr><td><a href="/player/13">Тест В</a></td><td>1</td><td></td></tr></table>"""
        a, b, c = parse_protocol("ligastart", page(block))["players"]
        self.assertEqual((a["goals"], a["played"]), (0, False))
        self.assertEqual((b["goals"], b["played"]), (None, None))
        self.assertEqual((c["goals"], c["played"]), (1, True))


if __name__ == "__main__":
    unittest.main()
