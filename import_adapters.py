"""Read-only adapters for the two league platforms. No URL comes from an HTTP body."""
from __future__ import annotations

import json
import re
from datetime import datetime
from urllib.parse import urljoin, urlsplit

from nagradion_public import PublicPageData, catalog_entries, protocol_players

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
    # A 12/13 age group does not establish the season; don't substitute the current year.
    match = re.search(r"(?<!\d)(20\d\d|\d\d)\s*[/–-]\s*(\d\d|20\d\d)(?!\d)", title or "")
    season = None
    if match and ("дет" not in title.casefold() and "г.р" not in title.casefold() or len(match[1]) == 4):
        season = match[0]
    match = re.search(r"(?<!\d)([4-8])\s*(?:[xх×*]|на)\s*\1(?!\d)", title or "", re.I)
    game = f"{match[1]}×{match[1]}" if match else None
    if not game and re.search(r"\bфутзал\w*", title or "", re.I):
        game = "5×5"
    return {"season": season, "format": game}


def catalog(source, soup):
    result = {}
    if source in NAGRADION:
        for tid, title, sport, age in catalog_entries(PublicPageData(soup)):
            if details(title + " " + sport)["format"] or "мини-футбол" in sport.casefold():
                result[tid] = title
    for tag in soup.select("a[href*='/tournament']"):
        link = local_path(source, tag["href"])
        found = re.fullmatch(r"/tournament/?(\d{1,16})(?:/(?:calendar|tables?|stats))?", link)
        if not found:
            continue
        label = tag.get_text(" ", strip=True) or tag.get("title", "")
        if not label or label.casefold() in ("таблица", "вся таблица", "статистика", "календарь"):
            continue
        result.setdefault(found[1], label[:240])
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


def _nuxt_calendar(soup, tid):
    data = PublicPageData(soup)
    found, recognized = {}, False
    for row in data.records("route", "tournamentId", "score"):
        if str(data.value(row["tournamentId"])) != tid:
            continue
        m = re.fullmatch(rf"/tournament{tid}/match/(\d{{1,16}})/?", data.read(row, "route", str))
        if not m:
            continue
        score = data.read(row, "score", dict)
        scores = data.read(score, "scores", list)
        recognized |= isinstance(data.value(score.get("scores")), list) and not scores
        for ref in scores:
            game = data.value(ref)
            values = data.read(game, "values", dict)
            home, away = (digits(data.value(values.get(side))) for side in ("home", "away"))
            if home is None or away is None:
                continue
            teams = data.read(row, "teams", dict)
            def name(side):
                info = data.read(teams, side, dict) or data.read(row, side, dict)
                return data.read(info, "name", str) or None
            found[m[1]] = dict(match_id=m[1], date=_date(data.read(row, "publicDate", str)),
                               home_score=home, away_score=away, home_team=name("home"), away_team=name("away"))
            break
    return found, recognized


def _scope(tag):
    # Exclude navigation and unrelated result widgets on competition pages.
    return not tag.find_parent(["aside", "footer", "nav", "header"]) and not tag.find_parent(
        class_=re.compile(r"(?:sidebar|side-bar|blk-(?:matches|tournaments)widget)", re.I))


def parse_calendar(source, tid, soup):
    """Return final games, an explicitly empty calendar, or None on schema mismatch."""
    found, empty = _nuxt_calendar(soup, tid) if source in NAGRADION else ({}, False)
    pattern = rf"/tournament{tid}/match/(\d{{1,16}})" if source in NAGRADION else r"/match/(\d{1,16})"
    for link in soup.select("a[href*='/match/']"):
        m = re.fullmatch(pattern, local_path(source, link["href"]))
        if not m or not _scope(link) or m[1] in found:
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
        pair = re.search(r"(?<!\d)(\d{1,2})\s*[-–:]\s*(\d{1,2})(?!\d)", score_text)
        if not pair or (":" in pair[0] and not score_tag and len(pair[2]) == 2 and ":" in text
                        and not re.search(r"\s:|:\s", score_text)):
            # A kickoff time (21:30) is not a result.
            continue
        if re.search(r"отмен[её]н|перенес[её]н|не состоялся", text, re.I):
            continue
        teams = list(dict.fromkeys(a.get_text(" ", strip=True) for a in row.select("a[href*='/team/']")))
        if len(teams) < 2:
            teams = [a.get_text(" ", strip=True) for a in row.select("[class*='team-name'],[class*='team__name']")]
        when = row.find("time")
        found[m[1]] = {
            "match_id": m[1], "home_score": int(pair[1]), "away_score": int(pair[2]),
            "home_team": teams[0] if len(teams) == 2 else None, "away_team": teams[1] if len(teams) == 2 else None,
            "date": _date(when.get("datetime") if when and when.get("datetime") else text),
        }
    if found or empty or re.search(r"(?:нет заверш[её]нных матчей|матчей пока нет|матчи не найдены)",
                                   soup.get_text(" ", strip=True), re.I):
        return list(found.values())
    return None


def _nuxt_protocol(soup):
    data = PublicPageData(soup)
    rows = protocol_players(data)
    if not rows:
        return None
    result = {"players": rows}
    for item in data.records("tournament", "teams"):
        teams = data.read(item, "teams", dict)
        sides = [data.read(teams, side, dict) for side in ("home", "away")]
        if all("lineup" in team for team in sides):
            result.update(home_team=data.read(sides[0], "name", str), away_team=data.read(sides[1], "name", str))
            break
    # In the public format the lineup is evidence of a protocol, not time played.
    known = {str(data.value(p["playerId"])) for p in data.records("playerId", "events")
             if isinstance(data.value(p["events"]), list)}
    for row in rows:
        row["in_protocol"] = True
        if str(row["player_id"]) not in known:
            row.update(dict.fromkeys(STATS))
        if not row.get("assists_known") and not row.get("assists"):
            row["assists"] = None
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
            result[m[1]] = dict(player_id=m[1], name=link.get_text(" ", strip=True), in_protocol=True,
                                 team=lookup("команда", "клуб") or table.get("data-team"),
                                 goals=digits(lookup("г", "голы")), assists=digits(lookup("п", "передачи", "пас")),
                                 yellow_cards=digits(lookup("жк")), red_cards=digits(lookup("кк")),
                                 played=bool(digits(lookup("мин", "минуты"))) or None)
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
                totals[key] = totals.get(key, 0) + (int(n[1]) if n else 1)
        rows[m[1]] = dict(player_id=m[1], name=link.get_text(" ", strip=True),
                          team=team.get("data-team") if team else None, in_protocol=True, **totals)
    return list(rows.values())


def parse_protocol(source, soup):
    if source in NAGRADION:
        info = _nuxt_protocol(soup) or _old_protocol(soup)
        if info:
            return info
    rows = _table_protocol(source, soup)
    if not rows and source not in NAGRADION:
        rows = _join_protocol(source, soup)
    if rows:
        return {"players": rows}
    text = soup.get_text(" ", strip=True)
    if re.search(r"протокол (?:ещ[её] |пока )?не опубликован|нет опубликованного протокола|"
                 r"протокол (?:не заполнен|отсутствует)|игроки на матч не заявлены", text, re.I):
        return {"unpublished": True}
    return None
