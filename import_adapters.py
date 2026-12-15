"""Read-only adapters for the two league platforms. No URL comes from an HTTP body."""
from __future__ import annotations

import json
import re
from datetime import datetime
from urllib.parse import parse_qs, urljoin, urlsplit

from nagradion_public import (PublicPageData, catalog_entries, empty_lineups, lineup_record,
                              match_score, protocol_players)

BASE = {
    "liga5x5": "https://liga5x5.ru",
    "ligastart": "https://ligastart.ru",
    "ffge": "https://ffge.nagradion.ru",
    "ekabyte": "https://xn--80aacoxc4d.xn--p1ai",
}
NAGRADION = {"ffge", "ekabyte"}
STATS = ("goals", "assists", "yellow_cards", "red_cards")


def digits(value):
    return int(value) if re.fullmatch(r"[0-9]{1,9}", str(value)) else None


def field_id(value):
    if not re.fullmatch(r"[0-9]{1,16}", str(value)):
        raise ValueError("Ожидался числовой ID")
    return str(value)


def league_url(source, tournament=None, match=None):
    base = BASE[source]
    if tournament is None:
        return base + ("/tournament-plan" if source in NAGRADION else "/tournaments")
    tid = field_id(tournament)
    root = f"{base}/tournament{tid}" if source in NAGRADION else f"{base}/tournament/{tid}"
    if match is None:
        return root + "/calendar"
    mid = field_id(match)
    return f"{root}/match/{mid}" if source in NAGRADION else f"{base}/match/{mid}?active=protocol"


def local_path(source, href):
    try:
        url = urlsplit(urljoin(BASE[source], href))
        if url.scheme == "https" and url.netloc.encode("idna").decode() == urlsplit(BASE[source]).netloc:
            return url.path.rstrip("/")
    except (ValueError, UnicodeError):
        pass
    return ""


def details(title):
    """Do not mistake youth birth years for a competition season."""
    title = title or ""
    season = None
    for match in re.finditer(r"(?<!\d)(20\d\d|\d\d)\s*[/–-]\s*(20\d\d|\d\d)(?!\d)", title):
        before, after = title[:match.start()], title[match.end():]
        if re.match(r"\s*(?:г\.?\s*р\.?|год[ао]?\s+рожд)", after, re.I):
            continue
        if len(match[1]) == 2 and not re.search(r"сезон\s*$", before, re.I) and (
                re.search(r"дет|юнош|девоч|мальчик|г\.\s*р", title, re.I)
                or re.search(r"лига\s+5[хx×]5\s*·?\s*$", before, re.I)):
            continue
        season = match[0]
        break
    match = re.search(r"(?<!\d)(\d{1,2})\s*(?:[xх×*]|на)\s*\1(?!\d)", title, re.I)
    game = None
    if match:
        if 4 <= int(match[1]) <= 8:
            game = f"{match[1]}×{match[1]}"
    elif re.search(r"\bфутзал\w*|мини[\s\-–‑]+футбол", title, re.I):
        game = "5×5"
    return {"season": season, "format": game}


def _catalog_label(title, sport):
    # Some children's tournaments only record the game size in the sport field.
    fmt = details(f"{title} {sport}")["format"]
    if not fmt:
        return None
    return title if details(title)["format"] == fmt else f"{title} · {fmt}"



def _correct_page(source, soup, url):
    """A redirect or a cached widget can be valid HTML for a different game."""
    canonical = soup.select_one('link[rel~="canonical"][href]')
    if not canonical:
        return True
    path = local_path(source, canonical["href"])
    return path == urlsplit(url).path


def _notice(soup, pattern):
    # A sidebar can refer to an unrelated, unpublished match.
    return any(_scope(node) for node in soup.find_all(string=re.compile(pattern, re.I))
               if node.parent.name not in ("script", "style", "template"))


def _empty_table(soup, kind):
    """Require the expected header and zero data rows; unknown rows are not zero."""
    for table in soup.select("table"):
        if not _scope(table):
            continue
        headers = {th.get_text(" ", strip=True).casefold().replace("ё", "е") for th in table.select("th")}
        if not headers or table.select_one("td"):
            continue
        if kind == "catalog" and headers.intersection(("турнир", "соревнование", "название турнира")):
            return True
        if kind == "calendar" and "счет" in headers and headers.intersection(("матч", "команда", "дата", "хозяева")):
            return True
        if (kind == "protocol" and "игрок" in headers and not headers.intersection(("и", "игры", "матчи", "овр"))
                and ("команда" in headers or table.find_parent(class_=re.compile("protocol|lineup", re.I))
                     or re.search("protocol|lineup", " ".join(table.get("class", [])), re.I))):
            return True
    return False


def catalog(source, soup, *, meta=None):
    if not _correct_page(source, soup, league_url(source)):
        return {}
    result = {}
    seen = set()
    if source in NAGRADION:
        for tid, title, sport, _age in catalog_entries(PublicPageData(soup)):
            seen.add(tid)
            label = _catalog_label(title, sport)
            if label:
                result[tid] = label[:240]
    for tag in soup.select("a[href*='/tournament']"):
        if not _scope(tag):
            continue
        link = local_path(source, tag["href"])
        found = re.fullmatch(r"/tournament/?(\d{1,16})(?:/(?:calendar|tables?|stats))?", link)
        if not found or found[1] in seen:
            continue
        heading = tag.select_one(".blk-tarchive__title")
        label = (heading or tag).get_text(" ", strip=True) or tag.get("title", "")
        if source in NAGRADION and (row := tag.find_parent("tr")):
            cells = [cell.get_text(" ", strip=True) for cell in row.find_all("td", recursive=False)]
            if cells:
                label = cells[1] if len(cells) > 1 and cells[0].isdigit() else cells[0]
                label = _catalog_label(label, " ".join(cells))
        if not label or label.casefold() in ("таблица", "вся таблица", "статистика", "календарь", "расписание"):
            continue
        if heading:
            result[found[1]] = label[:240]
        else:
            result.setdefault(found[1], label[:240])
    if meta is not None and not result:
        meta["empty"] = bool(seen or _empty_table(soup, "catalog") or
                             _notice(soup, r"турниров (?:пока )?нет|турниры не найдены"))
    return result


def _date(text):
    iso = re.search(r"\d{4}-\d\d-\d\d", text or "")
    if iso:
        return iso[0]
    dotted = re.search(r"\b\d{1,2}\.\d{1,2}\.20\d\d\b", text or "")
    if dotted:
        try:
            return datetime.strptime(dotted[0], "%d.%m.%Y").date().isoformat()
        except ValueError:
            pass
    return None


_MONTHS = {name: number for number, name in enumerate((
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
), start=1)}
_RU_DATE = re.compile(r"\b(\d{1,2})\s+(" + "|".join(_MONTHS) + r")\b(?:\s+(20\d\d))?", re.I)


def _period(soup):
    tag = soup.select_one(".blk-tournamentheader__info-dates")
    dates = _RU_DATE.findall(tag.get_text(" ", strip=True).lower()) if tag else []
    if len(dates) != 2 or not all(item[2] for item in dates):
        return None
    try:
        start, end = (datetime(int(year), _MONTHS[month], int(day)).date() for day, month, year in dates)
    except ValueError:
        return None
    return (start, end) if start <= end else None


def _fixture_date(text, period):
    date = _date(text)
    if date:
        return date
    found = _RU_DATE.search(text.lower())
    if not found:
        return None
    day, month, year = found.groups()
    # A group header like "4 октября" has no year. Resolve it only if unambiguous.
    years = [int(year)] if year else (range(period[0].year, period[1].year + 1) if period else [])
    options = []
    for number in years:
        try:
            value = datetime(number, _MONTHS[month], int(day)).date()
        except ValueError:
            continue
        if year or period[0] <= value <= period[1]:
            options.append(value.isoformat())
    return options[0] if len(options) == 1 else None


def _round_urls(source, tid, soup):
    """Use the site's round selector, never an arbitrary URL from markup."""
    if source in NAGRADION:
        return []
    root = league_url(source, tid)
    urls, current = {}, set()
    for link in soup.select(".blk-tcalendar__rounds-options a[href]"):
        href = link["href"]
        if local_path(source, href) != urlsplit(root).path:
            continue
        query = parse_qs(urlsplit(href).query)
        ids = query.get("round_id", [])
        if len(ids) != 1 or not re.fullmatch(r"[0-9]{1,16}", ids[0]):
            continue
        if link.find_parent(class_="blk-tcalendar__rounds-option--active"):
            current.add(ids[0])
        urls[ids[0]] = f"{root}?round_id={ids[0]}&type=dates"
    return [url for rid, url in urls.items() if rid not in current]


def _nuxt_calendar(soup, tid, future):
    data = PublicPageData(soup)
    found = {}
    for row in data.records("route", "tournamentId", "score"):
        if str(data.value(row["tournamentId"])) != tid:
            continue
        m = re.fullmatch(rf"/tournament{tid}/match/(\d{{1,16}})/?", data.read(row, "route", str))
        if not m:
            continue
        score = data.read(row, "score", dict)
        scores = data.read(score, "scores", list)
        if isinstance(data.value(score.get("scores")), list) and not scores:
            future.add(m[1])
        result, _ = match_score(data, scores)
        if not result:
            continue
        teams = data.read(row, "teams", dict)
        def name(side):
            info = data.read(teams, side, dict) or data.read(row, side, dict)
            return data.read(info, "name", str) or None
        tournament = data.read(row, "tournament", dict)
        attrs = details(data.read(tournament, "name", str))
        found[m[1]] = dict(match_id=m[1], date=_date(data.read(row, "publicDate", str)),
                           **{k: v for k, v in attrs.items() if v}, **result,
                           home_team=name("home"), away_team=name("away"))
    return found


def _scope(tag):
    # Exclude navigation and unrelated result widgets on competition pages.
    return not tag.find_parent(["aside", "footer", "nav", "header"]) and not tag.find_parent(
        class_=re.compile(r"(?:sidebar|side-bar|blk-(?:matches|tournaments)widget)", re.I))


def parse_calendar(source, tid, soup, *, meta=None):
    """Return final games, an explicitly empty calendar, or None on schema mismatch."""
    tid = field_id(tid)
    expected = league_url(source, tid)
    if not _correct_page(source, soup, expected):
        return None
    tab = soup.select_one(".blk-tcalendar__tabs-text[href]")
    if tab and local_path(source, tab["href"]) != urlsplit(expected).path:
        return None
    future = set()
    found = _nuxt_calendar(soup, tid, future) if source in NAGRADION else {}
    period = _period(soup)
    heading = soup.select_one(".blk-tournamentheader__title")
    attrs = details(heading.get_text(" ", strip=True) if heading else "")
    if period:
        first, last = period[0].year, period[1].year
        attrs["season"] = str(first) if first == last else f"{first}/{str(last)[-2:]}"
    # A league name is not proof of game size. The hall division in Liga 5x5
    # is the standard event; never override an explicitly advertised format.
    if (source == "liga5x5" and heading and not attrs["format"]
            and re.search(r"^зал\b", heading.get_text(strip=True), re.I)
            and not re.search(r"\d\s*[xх×*]\s*\d", heading.get_text(strip=True), re.I)):
        attrs["format"] = "5×5"
    pattern = rf"/tournament{tid}/match/(\d{{1,16}})" if source in NAGRADION else r"/match/(\d{1,16})"
    for link in soup.select("a[href*='/match/']"):
        m = re.fullmatch(pattern, local_path(source, link["href"]))
        if not m or not _scope(link) or m[1] in found or m[1] in future:
            continue
        row = (link.find_parent("tr") or link.find_parent(attrs={"data-match-id": True})
               or link.find_parent(class_=re.compile(r"(?:__item|__row|^match$|^match-card$|^match-row$)"))
               or link)
        if len({a["href"] for a in row.select('a[href*="/match/"]')}) > 1:
            row = link
        score_tag = row.select_one("[data-score], [class*='score'], [class*='result']")
        text = row.get_text(" ", strip=True)
        score_text = ((score_tag.get("data-score") or score_tag.get_text(" ", strip=True))
                      if score_tag else row.get("data-score") or link.get_text(" ", strip=True))
        if re.search(r"отмен[её]н|перенес[её]н|не состоялся", text, re.I):
            continue
        classes = row.get("class", [])
        unplayed = "js-tcal-game" in classes and "js-tcal-played" not in classes
        if (unplayed or re.fullmatch(r"[-–—]\s*[:–-]\s*[-–—]", score_text)
                or ("js-tcal-played" not in classes and not row.has_attr("data-score")
                    and not (score_tag and score_tag.has_attr("data-score"))
                    and re.fullmatch(r"(?:[01]?\d|2[0-3]):[0-5]\d", score_text))
                or re.search(r"не начался|запланирован", text, re.I)):
            future.add(m[1])
            continue
        pair = re.search(r"(?<!\d)(\d{1,2})\s*[-–:]\s*(\d{1,2})(?!\d)", score_text)
        if not pair or (":" in pair[0] and not score_tag and len(pair[2]) == 2 and ":" in text
                        and not re.search(r"\s:|:\s", score_text)):
            # A kickoff time (21:30) is not a result.
            continue
        teams = list(dict.fromkeys(a.get_text(" ", strip=True) for a in row.select("a[href*='/team/']")))
        if len(teams) < 2:
            teams = [a.get_text(" ", strip=True) for a in row.select("[class*='team-name'],[class*='team__name']")]
        when = row.find("time")
        group = row.find_parent(class_="blk-tcalendar__unit")
        header = group.select_one(".blk-tcalendar__head-text") if group else None
        date_text = when.get("datetime") if when and when.get("datetime") else (
            header.get_text(" ", strip=True) if header else text)
        found[m[1]] = {
            **{k: v for k, v in attrs.items() if v},
            "match_id": m[1], "home_score": int(pair[1]), "away_score": int(pair[2]),
            "home_team": teams[0] if len(teams) == 2 else None, "away_team": teams[1] if len(teams) == 2 else None,
            "date": _fixture_date(date_text, period),
        }
    if meta is not None:
        meta.update(future=len(future - found.keys()), round_urls=_round_urls(source, tid, soup))
    if (found or future or _empty_table(soup, "calendar")
            or _notice(soup, r"нет заверш[её]нных матчей|матчей пока нет|матчи не найдены")):
        return list(found.values())
    return None


def _nuxt_protocol(soup, tid, mid):
    data = PublicPageData(soup)
    record, sides = lineup_record(data)
    if not record:
        return None
    tournament = data.read(record, "tournament", dict)
    tournament_id = data.value(tournament.get("id"))
    if tid and tournament_id is not None and str(tournament_id) != tid:
        return None
    header = next(data.records("info", "teams", "score"), None)
    score, match_id = match_score(data, data.read(header, "score", list))
    if mid and match_id is not None and str(match_id) != mid:
        return None
    rows = protocol_players(data, sides=sides)
    if not rows:
        return {"empty": True} if empty_lineups(data, sides) else None
    result = {"players": rows, "home_team": data.read(sides[0], "name", str),
              "away_team": data.read(sides[1], "name", str), **score}
    # In the public format the lineup is evidence of a protocol, not time played.
    for row in rows:
        row["in_protocol"] = True
        if not row.get("assists_known") and not row.get("assists"):
            row["assists"] = None
        if row.get("goals") or row.get("assists"):
            row["played"] = True
    return result


def _old_protocol(soup):
    for tag in soup.select("script"):
        text = tag.string or ""
        marker = re.search(r"""['"]GameProtocolBlock['"]\s*,\s*""", text)
        if not marker:
            continue
        data, _ = json.JSONDecoder().raw_decode(text[marker.end():])
        result = {"players": []}
        for field, side in (("hostProtocol", "home_team"), ("guestProtocol", "away_team")):
            team = data.get(field) or {}
            roster = team.get("protocol") or {}
            result[side] = team.get("team_name") or (team.get("team") or {}).get("name")
            for group in ("start_players", "substitute_players"):
                for row in roster.get(group) or []:
                    player_id = row.get("player_id") or row.get("person_id")
                    if not player_id or not row.get("full_name"):
                        continue
                    entry = {key: digits(row.get(key)) for key in STATS}
                    entry.update(player_id=player_id, name=row["full_name"], team=result[side],
                                 in_protocol=True, played=True if group == "start_players" else None)
                    result["players"].append(entry)
        if result["players"]:
            return result
    return None


def _table_protocol(source, soup):
    result = {}
    for table in soup.select("table"):
        if not _scope(table):
            continue
        columns = [th.get_text(" ", strip=True).split("(")[0].strip().lower() for th in table.select("th")]
        # A leaderboard in the sidebar is not a match lineup.
        if "игрок" not in columns or any(h in columns for h in ("овр", "игры", "матчи", "и")):
            continue
        if not (table.find_parent(class_=re.compile("protocol|lineup|squad|roster", re.I))
                or re.search("protocol|lineup|squad|roster", " ".join(table.get("class", [])), re.I)
                or "команда" in columns):
            continue
        for row in table.select("tr"):
            link = row.select_one("a[href*='/player/']")
            if not link:
                continue
            m = re.search(r"/player/(\d+)$", local_path(source, link["href"]))
            if not m:
                continue
            cells = [td.get_text(" ", strip=True) for td in row.find_all("td")]
            def lookup(*labels):
                return next((cells[i] for i, col in enumerate(columns) if col in labels and i < len(cells)), None)
            goals, assists = digits(lookup("г", "голы")), digits(lookup("п", "передачи", "пас"))
            minutes = digits(lookup("мин", "минуты"))
            played = True if goals or assists else (minutes > 0 if minutes is not None else None)
            result[m[1]] = dict(player_id=m[1], name=link.get_text(" ", strip=True), in_protocol=True,
                                team=lookup("команда", "клуб") or table.get("data-team"), played=played,
                                goals=goals, assists=assists, yellow_cards=digits(lookup("жк")),
                                red_cards=digits(lookup("кк")))
    return list(result.values())


def _join_protocol(source, soup):
    rows = {}
    for link in soup.select("a[href*='/player/']"):
        team_block = link.find_parent(class_=re.compile(r"protocol|lineup|squad|roster", re.I))
        if not team_block or not _scope(link):
            continue
        m = re.fullmatch(r"/player/(\d+)", local_path(source, link["href"]))
        if not m:
            continue
        row = link.find_parent(["li", "tr"]) or link.parent
        if not row or len(row.select("a[href*='/player/']")) != 1:
            continue
        team = link.find_parent(attrs={"data-team": True})
        unit = link.find_parent(class_="protocol__unit")
        team_link = unit.select_one(".protocol__team") if unit else None
        name_tag = link.select_one(".protocol__name") or link
        team_name = team_link.get_text(" ", strip=True) if team_link else (team.get("data-team") if team else None)
        totals = {}
        for event in row.select("[title], [data-event], [class*='event-'], [alt]"):
            desc = " ".join((event.get("title", ""), event.get("data-event", ""), event.get("alt", ""),
                             " ".join(event.get("class", [])))).casefold()
            key = next((k for k, rx in (("goals", r"\bгол\b|\bgoals?\b"),
                                        ("assists", r"передач|ассист|\bassist"),
                                        ("yellow_cards", r"ж[её]лтая|yellow"),
                                        ("red_cards", r"красная|red-card")) if re.search(rx, desc)), None)
            if key:
                n = re.search(r"[xх×]\s*(\d+)", event.get_text(" ", strip=True), re.I)
                # JoinSport renders the multiplier as a sibling, not inside the icon.
                sibling = event.find_next_sibling()
                if not n and sibling and "protocol__event-number" in sibling.get("class", []):
                    n = re.fullmatch(r"[xх×]\s*(\d+)", sibling.get_text(" ", strip=True), re.I)
                totals[key] = totals.get(key, 0) + (int(n[1]) if n else 1)
        # A whole roster may appear under "Стартовые составы"; only an actual
        # goal or assist demonstrates participation, not a shirt number or card.
        played = True if totals.get("goals") or totals.get("assists") else None
        rows[m[1]] = dict(player_id=m[1], name=name_tag.get_text(" ", strip=True),
                          team=team_name, in_protocol=True, played=played, **totals)
    return list(rows.values())


def parse_protocol(source, soup, *, match_id=None, tournament_id=None):
    mid = field_id(match_id) if match_id is not None else None
    tid = field_id(tournament_id) if tournament_id is not None else None
    if mid and tid and not _correct_page(source, soup, league_url(source, tid, mid)):
        return None
    score = {}
    if source in NAGRADION:
        info = _nuxt_protocol(soup, tid, mid) or _old_protocol(soup)
        if info:
            return info
    else:
        header = soup.select_one(".blk-matchheader__score-list")
        tournament = soup.select_one(".blk-matchheader__tournament[href]")
        if mid and header and header.has_attr("href") and local_path(source, header["href"]) != f"/match/{mid}":
            return None
        if tid and tournament and local_path(source, tournament["href"]).split("/")[:3] != ["", "tournament", tid]:
            return None
        if header:
            pair = [digits(t.get_text(strip=True)) for t in
                    header.select(".blk-matchheader__score-item:not(.blk-matchheader__score-item-middle)")]
            if len(pair) == 2 and None not in pair:
                score.update(home_score=pair[0], away_score=pair[1])
    rows = _table_protocol(source, soup)
    if not rows and source not in NAGRADION:
        rows = _join_protocol(source, soup)
    if rows:
        return {"players": rows, **score}
    if _notice(soup, r"протокол (?:ещ[её] |пока )?не опубликован|нет опубликованного протокола|"
                     r"протокол (?:не заполнен|отсутствует)|игроки на матч не заявлены"):
        return {"unpublished": True}
    if _empty_table(soup, "protocol"):
        return {"empty": True}
    return None


def supplemental_events_url(source, tid, mid, soup, data):
    """Request the official timeline only when the roster omits a scored goal."""
    if source in NAGRADION or not data.get("players"):
        return None
    score = [digits(data.get(key)) for key in ("home_score", "away_score")]
    if None in score or sum(digits(row.get("goals")) or 0 for row in data["players"]) >= sum(score):
        return None
    root = league_url(source, tid, mid)
    expected = root.partition("?")[0] + "?active=events"
    for tab in soup.select('a[href*="active=events"]'):
        if _scope(tab) and urljoin(root, tab["href"]) == expected:
            return expected
    return None


def merge_events(source, data, events_soup):
    """Add public, ID-backed scorers only if the timeline reconciles both sides."""
    if source in NAGRADION:
        return None
    header = events_soup.select_one(".blk-matchheader__score-list[href]")
    if header and local_path(source, header["href"]) != f"/match/{data.get('match_id')}":
        return None
    teams = (data.get("home_team"), data.get("away_team"))
    scores = [digits(data.get(key)) for key in ("home_score", "away_score")]
    if not all(teams) or None in scores:
        return None
    totals = [0, 0]
    scorers = {}
    for item in events_soup.select(".timeline__item"):
        events = item.select(".timeline__event")
        if len(events) != 2 or not _scope(item):
            continue
        for side, event in enumerate(events):
            if not event.select_one('.timeline__icon[title="Гол"]'):
                continue  # No attribution for own goals, cards, disallowed goals, etc.
            link = event.select_one(".timeline__name[href]")
            pid = re.fullmatch(r"/player/([0-9]{1,16})", local_path(source, link["href"])) if link else None
            if not pid or not link.get_text(" ", strip=True):
                return None
            player = scorers.setdefault(pid[1], {
                "player_id": pid[1], "name": link.get_text(" ", strip=True), "team": teams[side],
                "in_protocol": False, "played": True, "goals": 0,
            })
            if player["team"] != teams[side]:
                return None
            player["goals"] += 1
            totals[side] += 1
    if totals != scores or not scorers:
        return None

    players = []
    for row in data["players"]:
        scorer = scorers.pop(str(row["player_id"]), None)
        if not scorer:
            if row.get("goals"):
                return None  # Conflicting official attribution, not a missing event.
            players.append(row)
            continue
        if ((row.get("team") and row["team"] != scorer["team"])
                or (row.get("goals") or 0) > scorer["goals"]):
            return None
        players.append({**row, "goals": scorer["goals"], "played": True})
    return {**data, "players": [*players, *scorers.values()]}
