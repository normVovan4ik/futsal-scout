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


if __name__ == "__main__":
    unittest.main()
