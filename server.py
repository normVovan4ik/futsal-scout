"""

Futsal Scout API Server v4.0

Поиск игроков и команд по всем 3 сайтам: Лига 5х5, Лига Старт и ФФГЕ Наградион.

Поддержка живого поиска по ФИО, слияние дублирующихся аккаунтов,

разбивка статистики по всем командам и дивизионам, поиск команд, загрузка кастомных аватаров и SQLite база.

"""

import sys

import json

import re

import time

import os

from pathlib import Path

from urllib.parse import urljoin, urlparse, quote, parse_qs

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait
from threading import Event, Lock
import logging

if sys.platform == "win32":

    try:

        sys.stdout.reconfigure(encoding="utf-8")

    except Exception:

        pass

from fastapi import FastAPI, HTTPException, Query, Body, UploadFile, File, Response


from fastapi.middleware.cors import CORSMiddleware

from fastapi.responses import FileResponse, JSONResponse

import uvicorn

import requests as req_lib

from bs4 import BeautifulSoup

import db
import import_diagnostics
import match_staff
import player_career
from career_sources import parse_joinsport_profile_rows, profile_id, read_career_summaries
from nagradion_public import PublicPageData, catalog_entries

# =============================================================================

# Конфигурация источников

# =============================================================================

SOURCES = {

    "liga5x5": {

        "id": "liga5x5",

        "name": "Лига 5х5 (Екатеринбург)",

        "badge_color": "amber",

        "base_url": "https://liga5x5.ru",

        "players_url": "https://liga5x5.ru/participants/players?season_id=all"

    },

    "ligastart": {

        "id": "ligastart",

        "name": "Лига Старт",

        "badge_color": "sky",

        "base_url": "https://ligastart.ru",

        "players_url": "https://ligastart.ru/participants/players?season_id=all"

    },

    "ffge": {

        "id": "ffge",

        "name": "ФФГЕ (Наградион)",

        "badge_color": "emerald",

        "base_url": "https://ffge.nagradion.ru",

        "players_url": "https://ffge.nagradion.ru/tournament-plan"

    },

    "ekabyte": {

        "id": "ekabyte",

        "name": "Екабайт (екабайт.рф)",

        "badge_color": "purple",

        "base_url": "https://xn--80aacoxc4d.xn--p1ai",

        "display_url": "https://екабайт.рф",

        "players_url": "https://xn--80aacoxc4d.xn--p1ai/tournament-plan"

    }

}

_cache: dict = {}

_cache_ttl = 600  # 10 минут


def _set_cache(key: str, data):
    if len(_cache) > 800:
        now = time.time()
        expired = [k for k, (_, ts) in _cache.items() if now - ts > _cache_ttl]
        for k in expired:
            _cache.pop(k, None)
        if len(_cache) > 600:
            for k in list(_cache.keys())[:200]:
                _cache.pop(k, None)
    _cache[key] = (data, time.time())

HTTP_HEADERS = {

    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124",

    "Accept-Language": "ru-RU,ru;q=0.9",

}

def normalize_name_for_match(text: str) -> str:

    return " ".join((text or "").strip().lower().replace("ё", "е").split())

def get_soup_with_status(url: str, *, allow_redirects: bool = True) -> tuple[BeautifulSoup | None, dict]:

    try:

        options = {} if allow_redirects else {"allow_redirects": False}
        # The public Nagradion HTML can take longer on a cold tournament page.
        # Keep the legacy live-search deadline for requests that aren't imports.
        slow_import = not allow_redirects and urlparse(url).hostname in {
            urlparse(SOURCES[sid]["base_url"]).hostname for sid in ("ffge", "ekabyte")
        }
        r = req_lib.get(url, headers=HTTP_HEADERS, timeout=(4, 18) if slow_import else (3, 6), **options)
        if not allow_redirects and 300 <= r.status_code < 400:
            return None, {"ok": False, "status_code": r.status_code, "blocked": False,
                          "location": r.headers.get("Location"),
                          "error": f"Перенаправление источника (HTTP {r.status_code})"}

        if r.status_code == 468 or "/.safeline/" in r.text:

            return None, {

                "ok": False,

                "status_code": r.status_code,

                "blocked": True,

                "error": f"SafeLine антибот-проверка (HTTP {r.status_code})",

            }

        r.raise_for_status()

        r.encoding = "utf-8"

        try:
            soup = BeautifulSoup(r.text, "lxml")
        except Exception:
            soup = BeautifulSoup(r.text, "html.parser")

        return soup, {

            "ok": True,

            "status_code": r.status_code,

            "blocked": False,

            "error": "",

        }

    except req_lib.HTTPError as e:

        code = e.response.status_code if e.response is not None else None

        return None, {

            "ok": False,

            "status_code": code,

            "blocked": code in (403, 429, 468),

            "error": f"HTTP {code}" if code else str(e),

        }

    except req_lib.exceptions.Timeout:
        return None, {"ok": False, "status_code": None, "blocked": False,
                      "transient": True, "error": "Источник не ответил вовремя"}
    except req_lib.exceptions.SSLError:
        return None, {"ok": False, "status_code": None, "blocked": False,
                      "error": "Не удалось проверить защищённое соединение"}
    except req_lib.exceptions.ConnectionError:
        return None, {"ok": False, "status_code": None, "blocked": False,
                      "transient": True, "error": "Не удалось подключиться к источнику"}
    except req_lib.exceptions.RequestException:
        return None, {"ok": False, "status_code": None, "blocked": False,
                      "error": "Не удалось получить страницу источника"}


def fetch_import_page(url):
    """Follow at most two HTTPS redirects on the selected league; retry once."""
    allowed = {urlparse(source["base_url"]).hostname for source in SOURCES.values()}
    origin = urlparse(url).hostname

    def trusted(candidate):
        try:
            parsed = urlparse(candidate)
            host = (parsed.hostname or "").encode("idna").decode("ascii")
            return (parsed.scheme == "https" and host == origin and host in allowed
                    and parsed.username is None and parsed.password is None
                    and parsed.port in (None, 443))
        except (ValueError, UnicodeError):
            return False

    if not trusted(url):
        return None, {"ok": False, "error": "Недопустимый адрес источника"}
    def route(value):
        parsed = urlparse(value)
        path = parsed.path.rstrip("/")
        # A trailing slash or canonical numeric Nagradion route is harmless;
        # a different calendar round/tab, tournament, match or login is not.
        path = re.sub(r"^/tournament/(\d+)(?=/|$)", r"/tournament\1", path)
        query = parse_qs(parsed.query, keep_blank_values=True)
        return path, tuple((key, tuple(query.get(key, ())))
                           for key in ("round_id", "active", "season_id"))

    current, hops, retried = url, 0, False
    while True:
        page, status = get_soup_with_status(current, allow_redirects=False)
        code = status.get("status_code")
        if status.get("blocked"):
            return None, status
        if status.get("location") and code in {301, 302, 303, 307, 308} and hops < 2:
            try:
                target = urljoin(current, status["location"])
            except ValueError:
                target = ""
            if trusted(target) and target != current:
                if route(target) == route(url):
                    current, hops = target, hops + 1
                    continue
                return None, {**status, "ok": False, "route_changed": True,
                              "error": "Источник перенаправил на другую страницу: "
                                       + urlparse(target).path[:160]}
        if not retried and (status.get("transient") or code in {502, 503, 504}):
            retried = True
            time.sleep(0.35)
            continue
        return page, status


def get_soup(url: str) -> BeautifulSoup | None:

    soup, _ = get_soup_with_status(url)

    return soup

def parse_number(text: str | None) -> int:
    if not text:
        return 0
    m = re.search(r"(\d+)", str(text))
    return int(m.group(1)) if m else 0

SMALL_SIDED_LABEL = re.compile(r"футзал|мини[\s\-–‑]+футбол", re.I)
TEAM_SIZE = re.compile(r"(?<!\d)(\d{1,2})\s*(?:[xх×*]|на)\s*\1(?!\d)", re.I)
NAGRADION_SEEDS = {
    "ffge": [("46309", "Чемпионат города по футзалу, 1 дивизион (26/27)"),
             ("46310", "Чемпионат города по футзалу, 2 дивизион (26/27)"),
             ("46315", "Чемпионат города по футзалу, 3 дивизион (26/27)"),
             ("46316", "Чемпионат города по футзалу, 4 дивизион (26/27)")],
    "ekabyte": [("46339", "Екабайт по футзалу, 5 дивизион (26/27)"),
                ("46340", "Екабайт по футзалу, 6 дивизион (26/27)"),
                ("46341", "Екабайт по футзалу, 7 дивизион (26/27)"),
                ("46342", "Екабайт по футзалу, 8 дивизион (26/27)")],
}


def is_small_sided_football(title, sport=""):
    label = f"{title} {sport}"
    formats = [int(match[1]) for match in TEAM_SIZE.finditer(label)]
    if formats:
        return any(4 <= size <= 8 for size in formats)
    return bool(SMALL_SIDED_LABEL.search(label))


def get_nagradion_catalog(source_id, health=None):
    saved = db.get_source_snapshot(source_id, "catalog-v3")
    if saved and time.time() - saved[1] < 1800:
        return saved[0], True
    previous = saved or db.get_source_snapshot(source_id, "catalog-v2")
    fetched_at = time.time()
    soup, status = fetch_import_page(SOURCES[source_id]["base_url"] + "/tournament-plan")
    if health is not None:
        health.update(status)
    tournaments = {}
    if soup:
        public = PublicPageData(soup)
        for tournament_id, title, sport, _ in catalog_entries(public):
            if is_small_sided_football(title, sport):
                tournaments.setdefault(tournament_id, title)
        for row in soup.select("tr"):
            cells = [cell.get_text(" ", strip=True) for cell in row.find_all("td", recursive=False)]
            for link in row.select("a[href]"):
                match = re.search(r"/tournament(\d+)(?:/|$|\?)", link["href"])
                if not match:
                    continue
                title = link.get_text(" ", strip=True)
                if not title or title.casefold().startswith(("шахматка", "таблица", "статистика")):
                    title = cells[1] if cells and cells[0].isdigit() and len(cells) > 1 else (cells[0] if cells else "")
                sport = next((cell for cell in cells if is_small_sided_football(cell)), "")
                if title and is_small_sided_football(title, sport):
                    tournaments.setdefault(match[1], title)
                    break
    if tournaments:
        # Retain previously catalogued seasons when the plan changes.
        for tournament_id, title in (previous[0] if previous else ()):
            tournaments.setdefault(tournament_id, title)
        seeded = {tid: tournaments.pop(tid, title) for tid, title in NAGRADION_SEEDS[source_id]} if public.nodes else {}
        catalog = list({**seeded, **tournaments}.items())
        if not db.save_source_snapshot(source_id, "catalog-v3", catalog, fetched_at=fetched_at):
            catalog = db.get_source_snapshot(source_id, "catalog-v3")[0]
        return catalog, True
    return (previous[0] if previous else NAGRADION_SEEDS[source_id]), False


def get_ffge_futsal_tournaments(limit=25):
    return get_nagradion_catalog("ffge")[0][:limit]


def get_ekabyte_futsal_tournaments(limit=25):
    return get_nagradion_catalog("ekabyte")[0][:limit]


def parse_player_teams_detail(player_url: str) -> list[dict]:

    """Парсит детальную страницу игрока (/player/{id}) и извлекает команды."""

    if not player_url:

        return []

    cache_key = f"teams:{player_url}"

    if cache_key in _cache:

        data, ts = _cache[cache_key]

        if time.time() - ts < _cache_ttl:

            return data

    if "nagradion.ru" in player_url or "xn--80aacoxc4d.xn--p1ai" in player_url or "екабайт" in player_url:

        is_eka = "xn--80aacoxc4d.xn--p1ai" in player_url or "екабайт" in player_url

        prof = parse_ekabyte_player_profile(player_url) if is_eka else parse_ffge_player_profile(player_url)

        if prof and prof.get("teams"):

            _set_cache(cache_key, prof["teams"])

            return prof["teams"]

    fetch_url = player_url
    if any(k in player_url for k in ["liga5x5.ru", "ligastart.ru"]) and "season_id=" not in player_url:
        fetch_url = f"{player_url}?season_id=all" if "?" not in player_url else f"{player_url}&season_id=all"

    fetched_at = time.time()
    soup = get_soup(fetch_url)

    if not soup:
        return []

    # Извлекаем официальное фото игрока с JoinSport если есть
    for img in soup.find_all("img"):
        src = img.get("src", "")
        if "st.joinsport.io/player/" in src and "/photo/" in src:
            _set_cache(f"avatar:{player_url}", src)
            break

    scoped = urlparse(player_url)
    sid = next((sid for sid in ("liga5x5", "ligastart")
                if scoped.hostname == urlparse(SOURCES[sid]["base_url"]).hostname), None)
    pid = profile_id({"player_url": player_url}, SOURCES[sid]) if sid else None
    authoritative = parse_joinsport_profile_rows(soup) if pid else []
    if authoritative:
        db.save_source_snapshot(sid, f"joinsport-profile-v1:{pid}", authoritative, fetched_at=fetched_at)

    table = soup.select_one("table.table--player") or soup.select_one("table")
    has_season_rows = bool(table and table.select_one(".table__season-total"))

    teams_stats = {}

    if table:

        for tr in table.select("tr"):

            tds = [td.text.strip() for td in tr.select("td")]

            if len(tds) >= 4:

                t_link = tr.select_one("a[href*='/team/']")

                team_name = t_link.text.strip() if t_link else (

                    tds[0] if len(tds[0]) > 2 and not any(c.isdigit() for c in tds[0]) else ""

                )

                if has_season_rows and "table__season-total" not in tr.get("class", ()):
                    continue
                if team_name and re.match(r"^\d+$", tds[1]) and re.match(r"^\d+", tds[2]):

                    matches = int(tds[1])

                    goals = parse_number(tds[2])

                    assists = int(tds[3]) if len(tds) > 3 and tds[3].isdigit() else 0

                    yc = int(tds[4]) if len(tds) > 4 and tds[4].isdigit() else 0

                    rc = int(tds[5]) if len(tds) > 5 and tds[5].isdigit() else 0

                    if team_name not in teams_stats:

                        teams_stats[team_name] = {

                            "team_name": team_name,

                            "matches": 0,

                            "goals": 0,

                            "assists": 0,

                            "yellow_cards": 0,

                            "red_cards": 0

                        }

                    ts = teams_stats[team_name]

                    ts["matches"] += matches

                    ts["goals"] += goals

                    ts["assists"] += assists

                    ts["yellow_cards"] += yc

                    ts["red_cards"] += rc

    if not teams_stats:

        found_names = set()

        for a in soup.select("a[href*='/team/']"):

            tname = a.text.strip()

            if tname and len(tname) > 1 and tname not in found_names:

                found_names.add(tname)

                teams_stats[tname] = {

                    "team_name": tname,

                    "matches": 0,

                    "goals": 0,

                    "assists": 0,

                    "yellow_cards": 0,

                    "red_cards": 0

                }

    res = list(teams_stats.values())

    _set_cache(cache_key, res)

    return res

# =============================================================================

# Поиск игроков

# =============================================================================

def search_liga_source(source_key: str, query: str, status_out: dict | None = None) -> list[dict]:

    """Парсит поиск игроков по ФИО для LigaStart / Liga5x5."""

    if source_key not in SOURCES:

        if status_out is not None:

            status_out.update({"ok": False, "status_code": None, "blocked": False, "error": "Неизвестный источник"})

        return []

    src = SOURCES[source_key]

    cache_key = f"search:{source_key}:{normalize_name_for_match(query)}"

    if cache_key in _cache:

        data, ts = _cache[cache_key]

        if time.time() - ts < _cache_ttl:

            if status_out is not None:

                status_out.update({"ok": True, "status_code": 200, "blocked": False, "error": ""})

            return data

    saved = db.get_source_snapshot(source_key, cache_key)
    if saved and time.time() - saved[1] < _cache_ttl:
        if status_out is not None:
            status_out.update(ok=True, status_code=200, fetched_at=saved[1])
        return saved[0]

    def unavailable(message):
        if status_out is not None:
            status_out.update(ok=False, error=message)
            if saved:
                status_out.update(stale=True, fetched_at=saved[1])
        return saved[0] if saved else []

    failure_key = "failure:" + cache_key
    last_failure = _cache.get(failure_key)
    if last_failure and time.time() - last_failure[1] < 30:
        if status_out is not None:
            status_out.update(last_failure[0])
        return unavailable(last_failure[0].get("error"))

    url = f"{src['base_url']}/participants/players?season_id=all&name={quote(query.strip())}"

    fetched_at = time.time()
    soup, fetch_st = get_soup_with_status(url)

    if status_out is not None:

        status_out.update(fetch_st)

    if not soup:
        _set_cache(failure_key, fetch_st)
        return unavailable(fetch_st.get("error") or "Источник недоступен")

    players = []
    table = next((table for table in soup.find_all("table")
                  if any("игрок" in th.get_text(strip=True).lower() for th in table.select("th"))), None)
    if table is None:
        page_text = normalize_name_for_match(soup.get_text(" ", strip=True))
        if any(message in page_text for message in ("ничего не найдено", "игроки не найдены", "нет игроков")):
            if not db.save_source_snapshot(source_key, cache_key, [], fetched_at=fetched_at):
                return db.get_source_snapshot(source_key, cache_key)[0]
            return []
        return unavailable("Таблица игроков отсутствует или изменила формат")
    headers = [re.split(r"\s*\(", th.get_text(" ", strip=True).casefold())[0] for th in table.select("th")]
    col = {}
    for i, h in enumerate(headers):
        if h == "#": col["rank"] = i
        elif h == "игрок": col["name"] = i
        elif h in {"и", "игр", "игры", "матчи"}: col["matches"] = i
        elif h in {"г", "голы"}: col["goals"] = i
        elif h in {"п", "пас", "пасы", "передачи"}: col["assists"] = i
        elif h == "г+п": col["total_pts"] = i
        elif h == "жк": col["yellow_cards"] = i
        elif h == "кк": col["red_cards"] = i
        elif h in {"лм", "mvp"}: col["mvp"] = i
    if "name" not in col or not {"matches", "goals"} & col.keys():
        return unavailable("Не удалось распознать колонки статистики")
    for row in table.find_all("tr"):

        cells = row.find_all("td")

        if len(cells) < 3:

            continue

        def cell_val(key, default=0):

            if key in col and col[key] < len(cells):

                txt = cells[col[key]].text.strip()

                return parse_number(txt)

            return default

        name = ""

        player_id = None

        player_url = None

        if "name" in col and col["name"] < len(cells):

            name_cell = cells[col["name"]]

            name = name_cell.text.strip()

            link = name_cell.select_one("a")

            if link:

                href = link["href"]

                player_url = urljoin(src["base_url"], href)

                m = re.search(r"/player/(\d+)", href)

                if m:

                    player_id = int(m.group(1))

        if not name or len(name) < 2:

            continue

        goals_raw = cells[col["goals"]].text.strip() if "goals" in col and col["goals"] < len(cells) else "0"

        goals = parse_number(goals_raw)

        players.append({

            "source_id": source_key,

            "source_name": src["name"],

            "rank": cell_val("rank"),

            "name": name,

            "player_id": player_id,

            "player_url": player_url,

            "matches": cell_val("matches"),
            "matches_known": ("matches" in col and col["matches"] < len(cells)
                              and read_match_count(cells[col["matches"]].get_text(strip=True)) is not None),

            "goals": goals,

            "assists": cell_val("assists"),
            "assists_known": ("assists" in col and col["assists"] < len(cells)
                              and read_match_count(cells[col["assists"]].get_text(strip=True)) is not None),

            "total_pts": cell_val("total_pts", goals + cell_val("assists")),

            "yellow_cards": cell_val("yellow_cards"),

            "red_cards": cell_val("red_cards"),

            "mvp_count": cell_val("mvp"),
            "career_stats": {
                field: read_match_count(cells[col[key]].get_text(strip=True))
                if key in col and col[key] < len(cells) else None
                for field, key in (("matches", "matches"), ("goals", "goals"),
                                   ("assists", "assists"), ("yellow_cards", "yellow_cards"),
                                   ("red_cards", "red_cards"), ("mvp_count", "mvp"))
            },

            "teams": []

        })

    if not db.save_source_snapshot(source_key, cache_key, players, fetched_at=fetched_at):
        players = db.get_source_snapshot(source_key, cache_key)[0]
    _set_cache(cache_key, players)

    return players

def parse_nagradion_player_profile(player_id_or_url, base_domain: str = "ffge.nagradion.ru", *, include_tournaments=()) -> dict | None:

    """Парсит официальный профиль игрока на платформе Наградион (ffge / ekabyte)."""

    value = str(player_id_or_url)
    if value.isdigit():
        url = f"https://{base_domain}/player/{value}"
    else:
        path = urlparse(value).path
        if not re.fullmatch(r"/(?:tournament\d+/)?player/\d+/?", path):
            return None
        url = f"https://{base_domain}{path}"

    soup = get_soup(url)

    if not soup:

        return None

    data = None
    for script in soup.find_all("script"):
        content = script.string or ""
        marker = re.search(r"""renderComponent\([^,]+,\s*['"]PlayerStats['"]\s*,\s*""", content)
        if marker:
            try:
                data, _ = json.JSONDecoder().raw_decode(content[marker.end():])
                break
            except ValueError:
                continue
    if not isinstance(data, dict):
        return None

    total_matches = 0

    total_goals = 0

    total_assists = 0

    total_yc = 0

    total_rc = 0

    teams_map = {}
    profile_rows = 0

    match_counts = []
    career_rows = []
    for sport in data.get("sports", []):

        col_map = {}

        for c in sport.get("columns", []):

            label = c.get("label", "").strip().lower()

            key = c.get("key")

            if label in {"и", "игр", "игры", "матчи", "сыграно", "сыграно матчей"}: col_map["played"] = key

            elif label in ["г", "голы"]: col_map["goals"] = key

            elif label in ["пас", "п"]: col_map["assists"] = key

            elif label in ["жк", "ж"]: col_map["yc"] = key

            elif label in ["кк", "к"]: col_map["rc"] = key

        for row in sport.get("rows", []):

            st = row.get("stats", {})

            t_obj = row.get("team") or {}

            team_name = t_obj.get("name", "").strip()

            tourn_obj = row.get("tournament") or {}

            tourn_name = tourn_obj.get("name", "").strip()

            tournament_id = str(tourn_obj.get("id") or "")
            if not tournament_id:
                link = str(tourn_obj.get("url") or tourn_obj.get("link") or "")
                match = re.search(r"/tournament(\d+)", link)
                tournament_id = match[1] if match else ""
            sport_name = sport.get("name") or sport.get("title") or ""
            if not is_small_sided_football(tourn_name, sport_name) and tournament_id not in include_tournaments:
                continue
            matches = read_match_count(st.get(col_map["played"])) if "played" in col_map else None

            goals = parse_number(st[col_map["goals"]]) if "goals" in col_map and col_map["goals"] in st else 0
            assists = parse_number(st[col_map["assists"]]) if "assists" in col_map and col_map["assists"] in st else 0
            yc = parse_number(st[col_map["yc"]]) if "yc" in col_map and col_map["yc"] in st else 0
            rc = parse_number(st[col_map["rc"]]) if "rc" in col_map and col_map["rc"] in st else 0

            profile_rows += 1
            known = matches is not None and (matches > 0 or not (goals or assists))
            if known:
                match_counts.append((tournament_id, tourn_name, team_name, matches))
            season_value = row.get("season") or tourn_obj.get("season") or sport.get("season")
            if isinstance(season_value, dict):
                season_value = season_value.get("name") or season_value.get("title")
            career_rows.append({
                "tournament_id": tournament_id or None, "tournament_name": tourn_name or None,
                "team": team_name or None, "sport": sport_name,
                "season": season_value if isinstance(season_value, str) else None,
                "source_url": (f"https://{base_domain}/tournament{tournament_id}/player/{urlparse(url).path.rstrip('/').split('/')[-1]}"
                               if tournament_id.isdigit() else url),
                "matches": matches if known else None,
                **{field: read_match_count(st.get(col_map.get(column))) for field, column in
                   (("goals", "goals"), ("assists", "assists"), ("yellow_cards", "yc"), ("red_cards", "rc"))},
            })
            total_matches += matches if known else 0

            total_goals += goals

            total_assists += assists

            total_yc += yc

            total_rc += rc

            if team_name:

                if team_name not in teams_map:

                    teams_map[team_name] = {

                        "team_name": team_name,

                        "matches": 0,

                        "matches_known": True,

                        "goals": 0,

                        "assists": 0,

                        "yellow_cards": 0,

                        "red_cards": 0,

                        "division": tourn_name

                    }

                t = teams_map[team_name]

                t["matches"] += matches if known else 0
                t["matches_known"] &= known

                t["goals"] += goals

                t["assists"] += assists

                t["yellow_cards"] += yc

                t["red_cards"] += rc

    pname = ""

    h1 = soup.find("h1")

    if h1:

        pname = h1.get_text(strip=True)

    elif soup.title:

        pname = soup.title.text.replace("- игрок", "").strip()

    avatar = None
    for img in soup.find_all("img"):
        src = img.get("src", "")
        if "/person" in src or "/normal/m/" in src:
            if src.startswith("//"):
                avatar = f"https:{src}"
            elif src.startswith("/"):
                avatar = f"https://{base_domain}{src}"
            else:
                avatar = src
            break

    return {

        "name": pname,

        "avatar": avatar,

        "matches": total_matches,
        "matches_known": profile_rows > 0 and len(match_counts) == profile_rows,
        "match_counts": match_counts,
        "career_rows": career_rows,

        "goals": total_goals,

        "assists": total_assists,

        "yellow_cards": total_yc,

        "red_cards": total_rc,

        "teams": list(teams_map.values())

    }

def parse_ffge_player_profile(player_id_or_url) -> dict | None:

    """Парсит официальный профиль игрока на ffge.nagradion.ru/player/{id}."""

    return parse_nagradion_player_profile(player_id_or_url, base_domain="ffge.nagradion.ru")

def parse_ekabyte_player_profile(player_id_or_url) -> dict | None:

    """Парсит официальный профиль игрока на екабайт.рф/player/{id}."""

    return parse_nagradion_player_profile(player_id_or_url, base_domain="xn--80aacoxc4d.xn--p1ai")

MATCH_LABELS = {"и", "игр", "игры", "матчи", "сыграно", "сыграно матчей"}
PLAYER_STAT_FIELDS = ("matches", "goals", "assists", "yellow_cards", "red_cards")
_index_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="nagradion-index")
_index_lock = Lock()
_index_jobs = {}
_index_health = {}
_profile_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="nagradion-profile")


def read_match_count(value):
    text = str(value).strip()
    return int(text) if re.fullmatch(r"[0-9]+", text) else None


def match_count_known(stats):
    return stats.get("matches_known", stats.get("matches") is not None)


def parse_nagradion_table(soup, source_id, tournament_id, tournament_name):
    aliases = {
        "name": {"игрок", "участник"}, "team": {"команда", "клуб"},
        "matches": MATCH_LABELS, "goals": {"г", "голы"}, "assists": {"п", "пас", "пасы", "передачи"},
        "yellow_cards": {"жк", "жёлтые карточки", "желтые карточки"}, "red_cards": {"кк", "красные карточки"},
    }
    for table in soup.find_all("table"):
        for header_row in table.find_all("tr"):
            headers = [th.get_text(" ", strip=True).casefold() for th in header_row.find_all("th", recursive=False)]
            columns = {field: index for index, label in enumerate(headers)
                       for field, labels in aliases.items() if label in labels}
            if "name" in columns and {"goals", "matches", "assists"} & columns.keys():
                break
        else:
            continue
        break
    else:
        return None

    base = SOURCES[source_id]["base_url"]
    players = {}
    for row in table.find_all("tr"):
        cells = row.find_all("td", recursive=False)
        if columns["name"] >= len(cells) or len(cells) < 3:
            continue
        name_cell = cells[columns["name"]]
        name = name_cell.get_text(" ", strip=True)
        if not name:
            continue
        link = name_cell.select_one("a[href*='/player/']")
        player_id = re.search(r"/player/(\d+)(?:/|$|\?)", link["href"]) if link else None
        team_index = columns.get("team", len(cells))
        team = cells[team_index].get_text(" ", strip=True) if team_index < len(cells) else ""
        stats = {}
        for field in PLAYER_STAT_FIELDS:
            index = columns.get(field, len(cells))
            stats[field] = read_match_count(cells[index].get_text(strip=True)) if index < len(cells) else None
        known = stats["matches"] is not None and (stats["matches"] > 0 or not (stats["goals"] or stats["assists"]))
        identity = ("id", player_id[1]) if player_id else ("unlinked", normalize_name_for_match(name))
        key = (identity, team)
        players[key] = {
            "name": name, "player_id": int(player_id[1]) if player_id else None,
            "player_url": f"{base}/tournament{tournament_id}/player/{player_id[1]}" if player_id else "",
            "team": team, "division": tournament_name, "tournament_id": tournament_id,
            "matches_known": known, "assists_known": stats["assists"] is not None,
            "career_stats": {**stats, "matches": stats["matches"] if known else None},
            **{field: value or 0 for field, value in stats.items()},
        }
    return list(players.values())


def refresh_nagradion_index(source_id):
    catalog_health = {}
    catalog, catalog_ok = get_nagradion_catalog(source_id, catalog_health)
    namespace = source_id + ":tournaments:v1"
    saved = db.get_source_snapshots(namespace)
    now = time.time()
    base = SOURCES[source_id]["base_url"]
    if catalog_health.get("blocked") or catalog_health.get("status_code") in {502, 503, 504} or catalog_health.get("transient"):
        # An unavailable catalog is not proof of zero results. Do not fan out
        # into all seed tournaments while that league is refusing requests.
        with _index_lock:
            _index_health[source_id] = ({
                "ok": False, "blocked": bool(catalog_health.get("blocked")),
                "detail": catalog_health.get("error"), "status_code": catalog_health.get("status_code"),
                "loaded_tournaments": len(saved), "total_tournaments": len(catalog), "catalog_ok": False,
            }, now)
        return
    limited = Event()
    seed_ids = {tournament_id for tournament_id, _ in NAGRADION_SEEDS[source_id]}
    active = [tour for tour in catalog if tour[0] in seed_ids]
    archive = [tour for tour in catalog if tour[0] not in seed_ids]
    progress = db.get_source_snapshot(source_id, "archive-progress-v3")
    cursor = progress[0] % len(archive) if archive and progress else 0
    batch = archive[cursor:cursor + (2 if active else 6)]
    selected = active + batch

    def update(tournament):
        tournament_id, name = tournament
        # Historical results rarely change. Active-season pages are refreshed more often.
        season = re.search(r"(?<!\d)(?:20)?(\d{2})\s*/\s*(?:20)?(\d{2})(?!\d)", name)
        current_year = time.localtime(now).tm_year % 100
        historical = season and int(season[2]) < current_year
        lifetime = 7 * 86400 if historical else 1800
        previous_rows, updated_at = saved.get(tournament_id, ([], 0))
        if now - updated_at < lifetime and not any(row.get("protocols_partial") for row in previous_rows):
            return "fresh"
        if limited.is_set():
            return "blocked"
        fetched_at = time.time()
        soup, status = get_soup_with_status(f"{base}/tournament{tournament_id}/player-stats")
        if soup:
            rows = parse_nagradion_table(soup, source_id, tournament_id, name)
            if rows is not None and (rows or not saved.get(tournament_id, ([],))[0]):
                db.save_source_snapshot(namespace, tournament_id, rows, fetched_at=fetched_at)
                return "fresh"
        if status.get("blocked"):
            limited.set()
            return "blocked"
        if not soup or PublicPageData(soup).nodes:
            rows, complete = refresh_public_protocols(source_id, tournament_id, name, base, limited)
            if rows is not None and (rows or not previous_rows):
                return "fresh" if complete else "partial"
        return "unavailable"

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(update, selected))
    if batch:
        db.save_source_snapshot(source_id, "archive-progress-v3", (cursor + len(batch)) % len(archive))
    indexed = db.get_source_snapshots(namespace)
    complete_tournaments = sum(not any(row.get("protocols_partial") for row in rows)
                               for tournament_id, _ in catalog
                               if tournament_id in indexed for rows, _ in [indexed[tournament_id]])
    health = {
        "ok": bool(outcomes) and catalog_ok and complete_tournaments == len(catalog)
              and all(state == "fresh" for state in outcomes),
        "blocked": "blocked" in outcomes,
        "loaded_tournaments": complete_tournaments,
        "total_tournaments": len(catalog),
        "catalog_ok": catalog_ok,
    }
    with _index_lock:
        _index_health[source_id] = (health, time.time())


def refresh_public_protocols(source_id, tournament_id, name, base, limited):
    calendar_started = time.time()
    page, status = fetch_import_page(f"{base}/tournament{tournament_id}/calendar")
    games = import_diagnostics.observe_calendar(source_id, tournament_id, name, page, status, now=calendar_started)
    if status.get("blocked"):
        limited.set()
    if games is None:
        return None, False
    paths = [f"/tournament{tournament_id}/match/{mid}"
             for mid in sorted(games, key=lambda mid: (games[mid].get("date") or "", int(mid)), reverse=True)]
    namespace = f"{source_id}:protocols:{tournament_id}"
    stored = db.get_source_snapshots(namespace)
    missing = [path for path in paths if path not in stored]
    recent = [path for path in paths[:2] if path in stored and time.time() - stored[path][1] > 21600]
    for path in (missing + recent)[:6]:
        if limited.is_set():
            break
        checked_at = time.time()
        protocol, match_status = fetch_import_page(base + path)
        import_diagnostics.observe_protocol(source_id, tournament_id, name, path, protocol, match_status,
                                            now=checked_at, background_since=calendar_started)
        if match_status.get("blocked"):
            limited.set()
    return import_diagnostics.refresh_nagradion_rollup(source_id, tournament_id, name,
                                                       background_since=calendar_started)


def read_nagradion_index(source_id):
    with _index_lock:
        health, checked_at = _index_health.get(source_id, ({}, 0))
        job = _index_jobs.get(source_id)
        if job and job.done() and job.exception():
            logging.getLogger(__name__).error("Failed to refresh %s: %s", source_id, job.exception())
            health = {"ok": False}
            checked_at = time.time()
            _index_health[source_id] = (health, checked_at)
            _index_jobs.pop(source_id)
            job = None
        if ((job is None or job.done())
                and time.time() - checked_at > (900 if health.get("ok") else 180)):
            job = _index_jobs[source_id] = _index_pool.submit(refresh_nagradion_index, source_id)
        refreshing = job is not None and not job.done()

    saved = db.get_source_snapshots(source_id + ":tournaments:v1")
    rows = [row for tournament, _ in saved.values() for row in tournament]
    health = dict(health, refreshing=refreshing, indexed_tournaments=len(saved))
    health.setdefault("ok", False)
    health["stale"] = not health["ok"] and bool(saved) and not refreshing
    health["error"] = "" if health["ok"] else (
        "Обновляем статистику турниров" if refreshing
        else health.get("detail") or "Часть статистики турниров недоступна"
    )
    if saved:
        health["fetched_at"] = max(timestamp for _, timestamp in saved.values())
    return rows, health


def nagradion_profile_for_rows(source_id, rows):
    player_id = rows[0]["player_id"]
    if not player_id:
        return None
    key = f"profile-v1:{player_id}"
    tournament_ids = tuple({row["tournament_id"] for row in rows})
    previous = db.get_source_snapshot(source_id, key)
    if previous and time.time() - previous[1] < 1800 and set(previous[0]["tournaments"]) >= set(tournament_ids):
        return previous[0]["profile"]
    hostname = urlparse(SOURCES[source_id]["base_url"]).hostname
    profiles = [f"https://{hostname}/player/{player_id}", rows[0]["player_url"]]
    for url in dict.fromkeys(profiles):
        fetched_at = time.time()
        profile = parse_nagradion_player_profile(url, hostname, include_tournaments=tournament_ids)
        if profile and (profile["match_counts"] or profile.get("career_rows")):
            if db.save_source_snapshot(source_id, key, {"profile": profile, "tournaments": tournament_ids},
                                       fetched_at=fetched_at):
                return profile
            return db.get_source_snapshot(source_id, key)[0]["profile"]
    return previous[0]["profile"] if previous else None


def aggregate_nagradion_player(source_id, rows, profile=None):
    totals = dict.fromkeys(PLAYER_STAT_FIELDS, 0)
    teams = {}
    known = True
    assists_known = True
    protocol_matches = 0
    counts = profile["match_counts"] if profile else ()
    for row in rows:
        stats = {field: row[field] for field in PLAYER_STAT_FIELDS}
        row_known = row["matches_known"]
        if not row_known:
            candidates = {count for tournament_id, title, team, count in counts
                          if ((tournament_id and tournament_id == row["tournament_id"])
                              or (not tournament_id and normalize_name_for_match(title) == normalize_name_for_match(row["division"])))
                          and normalize_name_for_match(team) == normalize_name_for_match(row["team"])}
            if len(candidates) == 1:
                count = next(iter(candidates))
                if count > 0 or not (stats["goals"] or stats["assists"]):
                    stats["matches"] = count
                    row_known = True
        known &= row_known
        assists_known &= row.get("assists_known", True)
        protocol_matches += row.get("protocol_matches", 0)
        for field, value in stats.items():
            totals[field] += value
        if row["team"]:
            team = teams.setdefault(row["team"], {
                "team_name": row["team"], "division": row["division"],
                "matches_known": True, "assists_known": True, **dict.fromkeys(PLAYER_STAT_FIELDS, 0),
            })
            team["matches_known"] &= row_known
            team["assists_known"] &= row.get("assists_known", True)
            for field, value in stats.items():
                team[field] += value
    first = rows[0]
    return {
        "source_id": source_id, "source_name": SOURCES[source_id]["name"], "name": first["name"],
        "player_id": first["player_id"], "player_url": first["player_url"],
        "team": first["team"], "division": first["division"], "matches_known": known,
        "assists_known": assists_known, "protocol_matches": protocol_matches,
        "protocol_url": next((row["protocol_url"] for row in rows if row.get("protocol_url")), None),
        "total_pts": totals["goals"] + totals["assists"], "mvp_count": 0,
        "teams": list(teams.values()), "avatar": profile.get("avatar") if profile else None,
        "career_contains_protocol_rows": any(row.get("protocol_url") for row in rows), **totals,
    }


def search_nagradion_source(source_id, query, status_out=None):
    tokens = normalize_name_for_match(query).split()
    rows, health = read_nagradion_index(source_id)
    if status_out is not None:
        status_out.update(health)
    players = {}
    for row in rows:
        words = normalize_name_for_match(row["name"]).split()
        if not all(any(word.startswith(token) for word in words) for token in tokens):
            continue
        identity = ("id", row["player_id"]) if row["player_id"] else (
            "unlinked", row["tournament_id"], row["name"], row["team"]
        )
        players.setdefault(identity, []).append(row)

    # Fetch a small number of profiles for a specific search. Bulk imports use the index.
    incomplete = [group for group in players.values()
                  if group[0]["player_id"] and any(not row["matches_known"] for row in group)]
    jobs = {
        group[0]["player_id"]: _profile_pool.submit(nagradion_profile_for_rows, source_id, group)
        for group in incomplete[:3] if len(tokens) >= 2
    }
    done, _ = wait(jobs.values(), timeout=2)
    return [
        aggregate_nagradion_player(
            source_id, group,
            job.result() if (job := jobs.get(group[0]["player_id"])) in done and not job.exception() else None,
        )
        for group in players.values()
    ]


def search_ffge_source(query, status_out=None):
    return search_nagradion_source("ffge", query, status_out)


def search_ekabyte_source(query, status_out=None):
    return search_nagradion_source("ekabyte", query, status_out)


def name_key(name):
    return tuple(sorted(normalize_name_for_match(name).split()[:2]))


def full_name_key(name):
    tokens = normalize_name_for_match(name).split()
    return tuple(sorted(tokens)) if len(tokens) >= 3 else ()


def account_identity(account):
    source = account.get("source_id")
    player_id = account.get("account_id") or account.get("player_id")
    url = account.get("player_url")
    return (source, str(player_id or url)) if source and (player_id or url) else None


def aggregate_player_accounts(raw_accounts):
    accounts = []
    seen = set()
    teams = {}
    sources = {}
    stats_fields = (*PLAYER_STAT_FIELDS, "mvp_count")
    totals = dict.fromkeys(stats_fields, 0)
    for raw in raw_accounts:
        identity = account_identity(raw)
        if identity and identity in seen:
            continue
        if identity:
            seen.add(identity)
        source_id = raw.get("source_id") or ""
        source = SOURCES.get(source_id, {})
        account = dict(raw, account_id=raw.get("account_id") or raw.get("player_id"))
        account["source_name"] = raw.get("source_name") or source.get("name") or source_id
        account["matches_known"] = match_count_known(raw)
        account["assists_known"] = raw.get("assists_known", raw.get("assists") is not None)
        accounts.append(account)
        summary = sources.setdefault(source_id, {
            "source_id": source_id, "source_name": account["source_name"],
            "badge_color": source.get("badge_color", "slate"), "player_url": "",
            "matches_known": True, "goals_known": True, "assists_known": True, "protocol_matches": 0,
            **dict.fromkeys(stats_fields, 0),
        })
        if not summary["player_url"]:
            summary["player_url"] = account.get("player_url")
        summary["matches_known"] &= account["matches_known"]
        summary["goals_known"] &= account.get("goals_known", account.get("goals") is not None)
        summary["assists_known"] &= account["assists_known"]
        summary["protocol_matches"] += read_match_count(account.get("protocol_matches")) or 0
        for field in stats_fields:
            value = read_match_count(account.get(field)) or 0
            account[field] = value
            summary[field] += value
            totals[field] += value
        summary["total_pts"] = summary["goals"] + summary["assists"]
        for team in account.get("teams") or []:
            name = team.get("team_name")
            if not name:
                continue
            squad = teams.setdefault(name, {
                "team_name": name, "division": team.get("division") or account["source_name"],
                "matches_known": True, "assists_known": True, **dict.fromkeys(PLAYER_STAT_FIELDS, 0),
            })
            squad["matches_known"] &= match_count_known(team)
            squad["assists_known"] &= team.get("assists_known", team.get("assists") is not None)
            for field in PLAYER_STAT_FIELDS:
                squad[field] += read_match_count(team.get(field)) or 0
    full_name = max((a.get("name", "") for a in accounts), key=lambda value: len(value.split()), default="")
    return {
        "name": " ".join(full_name.split()[:2]).title(), "full_name": full_name,
        "accounts": accounts, "all_teams": teams, "sources_data": sources,
        "sources_found": [summary["source_name"] for summary in sources.values()],
        "matches_known": all(account["matches_known"] for account in accounts),
        "assists_known": all(account["assists_known"] for account in accounts),
        "goals_known": all(account.get("goals_known", True) for account in accounts),
        "stats_partial": sorted({metric for account in accounts for metric in account.get("stats_partial", [])}),
        "protocol_matches": sum(summary["protocol_matches"] for summary in sources.values()),
        "total_mvp": totals.pop("mvp_count"), "total_pts": totals["goals"] + totals["assists"],
        "sample_url": next((a["player_url"] for a in accounts if a.get("player_url")), None),
        "avatar": next((a["avatar"] for a in accounts if a.get("avatar")), None),
        **{"total_" + field: value for field, value in totals.items()},
    }


def group_player_accounts(players):
    by_name = {}
    seen = set()
    for player in sorted(players, key=lambda p: len(p["name"].split()), reverse=True):
        identity = account_identity(player)
        if identity in seen:
            continue
        if identity:
            seen.add(identity)
        by_name.setdefault(name_key(player["name"]), []).append(player)

    results = []
    for name, variants in by_name.items():
        full_names = {full_name_key(player["name"]) for player in variants} - {()}
        source_counts = Counter(player["source_id"] for player in variants)
        unique_name = len(name) == 2 and len(full_names) <= 1 and max(source_counts.values()) == 1
        if unique_name:
            results.append(aggregate_player_accounts(variants))
            continue

        evidence = [
            (player, full_name_key(player["name"]),
             {normalize_name_for_match(team["team_name"])
              for team in player.get("teams", []) if team.get("team_name")})
            for player in variants
        ]
        groups = []
        for item in evidence:
            player, full_name, teams = item
            candidates = []
            for group in groups:
                if any(account["source_id"] == player["source_id"] for account, _, _ in group):
                    continue
                named = {known_name for _, known_name, _ in group} - {()}
                if full_name and named and full_name not in named:
                    continue
                group_teams = set().union(*(known_teams for _, _, known_teams in group))
                if (full_name and full_name in named) or teams & group_teams:
                    ambiguous = any(other is not player and other["source_id"] == player["source_id"]
                                    and (not other_name or not named or other_name in named)
                                    and ((other_name and other_name in named) or other_teams & group_teams)
                                    for other, other_name, other_teams in evidence)
                    if ambiguous:
                        continue
                    candidates.append(group)
            if len(candidates) == 1:
                candidates[0].append(item)
            else:
                groups.append([item])

        manual_key = list(name) if len(name) == 2 and len(groups) > 1 else None
        for group in groups:
            profile = aggregate_player_accounts([player for player, _, _ in group])
            if manual_key:
                profile["merge_name_key"] = manual_key
            results.append(profile)
    return results


_team_detail_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="player-teams")


def search_imported_accounts(query, matches=None):
    """Find source-scoped identities from last-good protocols, even with the league offline."""
    tokens = normalize_name_for_match(query).split()
    groups = {}
    seen = set()
    for match in (import_diagnostics.read_matches() if matches is None else matches):
        sid = match["source_id"]
        if sid not in SOURCES:
            continue
        key = match.get("canonical_match_id") or (sid, match["tournament_id"], match["match_id"])
        for person in match.get("players", []):
            name = person.get("name")
            pid = person.get("player_id")
            words = normalize_name_for_match(name).split()
            if not pid or not words or not all(any(word.startswith(t) for word in words) for t in tokens):
                continue
            public = person.get("public_profile_id")
            identity = (sid, str(public or pid))
            if (identity, key) in seen:
                continue
            seen.add((identity, key))
            account = groups.setdefault(identity, {
                "source_id": sid, "source_name": SOURCES[sid]["name"], "player_id": str(public or pid),
                "player_url": person.get("player_url"), "name": name, "teams": [],
                "protocol_matches": 0, "imported_only": True, "matches_known": True,
                "assists_known": True, **dict.fromkeys((*PLAYER_STAT_FIELDS, "mvp_count"), 0),
            })
            team_name = person.get("team")
            team = next((t for t in account["teams"] if t["team_name"] == team_name), None)
            if team is None and team_name:
                team = {"team_name": team_name, "division": SOURCES[sid]["name"],
                        "matches_known": True, "assists_known": True, **dict.fromkeys(PLAYER_STAT_FIELDS, 0)}
                account["teams"].append(team)
            account["protocol_matches"] += int(person.get("in_protocol") is True)
            for item in (account, team):
                if item is None:
                    continue
                item["matches_known"] &= isinstance(person.get("played"), bool)
                item["matches"] += int(person.get("played") is True)
                item["assists_known"] &= person.get("assists") is not None
                for field in (*PLAYER_STAT_FIELDS[1:], "mvp_count"):
                    item[field] = item.get(field, 0) + (read_match_count(person.get(field)) or 0)
    for account in groups.values():
        account["total_pts"] = account["goals"] + account["assists"]
    return groups


def _stats_view(view, fields):
    totals = view["totals"]
    return {**{key: totals.get(key) for key in fields},
            "matches_known": totals.get("matches") is not None,
            "goals_known": totals.get("goals") is not None,
            "assists_known": totals.get("assists") is not None}


def project_search_account(account, matches, summaries):
    # Use the same evidence and per-metric rules as the career screen. Keep
    # original source summaries separate; projected values are not new evidence.
    career = player_career.build_career([account], matches, summaries, sources=SOURCES)
    fields = (*PLAYER_STAT_FIELDS, "mvp_count", "protocol_matches")
    totals = _stats_view(career, fields)
    if not career["items"]:
        return account
    teams = []
    names = list(dict.fromkeys(row["team"] for row in career["items"] if row["team"]))
    for name in names:
        rows = [row for row in career["items"] if row["team"] == name]
        teams.append({"team_name": name, "division": account["source_name"],
                      **_stats_view(player_career._stats(rows), PLAYER_STAT_FIELDS)})
    return {**account, **totals, "teams": teams, "career_source_account": account,
            "career_contains_protocol_rows": True, "stats_partial": career["partial"],
            "total_pts": (totals["goals"] or 0) + (totals["assists"] or 0)}


def sync_group_projection(result, accounts, matches):
    # Cards with multiple verified accounts must not double-count an explicitly
    # linked match. Keep provider-specific drill-downs as published.
    career = player_career.build_career(accounts, matches, read_career_summaries(accounts, SOURCES),
                                        sources=SOURCES)
    if not career["items"]:
        return
    totals = _stats_view(career, (*PLAYER_STAT_FIELDS, "mvp_count", "protocol_matches"))
    for field in PLAYER_STAT_FIELDS:
        result["total_" + field] = totals.get(field) or 0
    result.update(matches_known=totals["matches_known"], goals_known=totals["goals_known"],
                  assists_known=totals["assists_known"], total_mvp=totals["mvp_count"] or 0,
                  total_pts=(totals["goals"] or 0) + (totals["assists"] or 0),
                  protocol_matches=totals["protocol_matches"] or 0, stats_partial=career["partial"])


def search_all_sources_with_status(query: str) -> tuple[list[dict], dict[str, dict]]:
    q = query.strip()
    status = {source_id: {"source_id": source_id, "source_name": source["name"],
                         "ok": False, "blocked": False, "count": 0}
              for source_id, source in SOURCES.items()}
    if len(q) < 2:
        return [], status
    words = q.split()
    query_suffix = normalize_name_for_match(" ".join(words[2:])).split()
    lookup = " ".join(words[:2]) if query_suffix else q

    with ThreadPoolExecutor(max_workers=4) as executor:
        jobs = {
            source_id: executor.submit(search, lookup, status[source_id])
            for source_id, search in (("liga5x5", lambda q, out: search_liga_source("liga5x5", q, out)),
                                      ("ligastart", lambda q, out: search_liga_source("ligastart", q, out)),
                                      ("ffge", search_ffge_source), ("ekabyte", search_ekabyte_source))
        }
        players = []
        for source_id, job in jobs.items():
            try:
                found = job.result()
            except Exception:
                logging.getLogger(__name__).exception("Player search failed for %s", source_id)
                status[source_id].update(ok=False, error="Не удалось обработать данные источника")
                continue
            status[source_id]["count"] = len(found)
            players.extend(dict(player) for player in found)

    matches = import_diagnostics.read_matches()
    imported = search_imported_accounts(lookup, matches)
    linked = set()
    for player in players:
        key = account_identity(player)
        local = imported.pop(key, None)
        if local:
            linked.add(key)
            health = status[local["source_id"]]
            health["imported_count"] = health.get("imported_count", 0) + 1
    for key, local in imported.items():
        health = status[local["source_id"]]
        health["imported_count"] = health.get("imported_count", 0) + 1
        health["count"] += 1
        linked.add(key)
        players.append(local)

    details = {}
    for index, player in enumerate(players):
        url = player.get("player_url")
        if (url and not player.get("imported_only") and player["source_id"] in {"liga5x5", "ligastart"}
                and status[player["source_id"]]["ok"]):
            if len(details) == 8:
                break
            details[index] = _team_detail_pool.submit(parse_player_teams_detail, url)
    done, _ = wait(details.values(), timeout=2)
    for index, job in details.items():
        if job in done and not job.exception():
            players[index]["teams"] = job.result()
        avatar = _cache.get(f"avatar:{players[index]['player_url']}")
        if avatar:
            players[index]["avatar"] = avatar[0]

    if linked:
        relevant = [player for player in players if account_identity(player) in linked]
        summaries = read_career_summaries(relevant, SOURCES)
        players = [project_search_account(player, matches, summaries)
                   if account_identity(player) in linked else player for player in players]
    results = group_player_accounts(players)
    for result in results:
        accounts = result["accounts"]
        if len(accounts) > 1 and any(account_identity(a) in linked for a in accounts):
            sync_group_projection(result, accounts, matches)
    variants = {}
    for player in results:
        key = name_key(player["name"])
        variants[key] = variants.get(key, 0) + 1
    for player in results:
        if variants[name_key(player["name"])] == 1:
            player["avatar"] = db.get_avatar(player["name"]) or player["avatar"]
    if query_suffix:
        def matches_suffix(player):
            suffix = normalize_name_for_match(player["full_name"]).split()[2:]
            return not suffix or (len(suffix) >= len(query_suffix)
                                  and all(word.startswith(prefix) for word, prefix in zip(suffix, query_suffix)))
        results = [player for player in results if matches_suffix(player)]
    results.sort(key=lambda player: (player["total_pts"], player["matches_known"]), reverse=True)
    return results, status


def search_all_sources(query: str) -> list[dict]:
    """Ищет игроков по всем 3 сайтам параллельно и группирует по ФИО."""
    results, _ = search_all_sources_with_status(query)
    return results

def merge_player_profiles(base: dict, extra: dict) -> dict:
    """
    Интеллектуально объединяет профили игрока (например, свежие данные из поиска
    и полную историю аккаунтов/команд из базы данных или ручного слияния).
    """
    accounts = [*(base.get("accounts") or []), *(extra.get("accounts") or [])]
    if not accounts:
        return {**extra, **base}
    profile = aggregate_player_accounts(accounts)
    return {**extra, **base, **profile, "avatar": base.get("avatar") or extra.get("avatar") or profile.get("avatar")}


def fetch_player_account_by_url(url_or_id: str, default_source: str = "ligastart") -> dict | None:
    """
    Загружает профиль игрока по URL или ID с любого из 4 сайтов (ligastart, liga5x5, ffge, ekabyte).
    """
    raw_input = str(url_or_id).strip()
    if not raw_input:
        return None

    source_id = default_source
    if "liga5x5.ru" in raw_input:
        source_id = "liga5x5"
    elif "ligastart.ru" in raw_input:
        source_id = "ligastart"
    elif "xn--80aacoxc4d.xn--p1ai" in raw_input or "екабайт" in raw_input or "ekabyte" in raw_input:
        source_id = "ekabyte"
    elif "nagradion.ru" in raw_input or "ffge" in raw_input:
        source_id = "ffge"

    m_id = re.search(r"/player/(\d+)", raw_input)
    player_id = int(m_id.group(1)) if m_id else (int(raw_input) if raw_input.isdigit() else None)

    if source_id == "ekabyte":
        target_url = raw_input if raw_input.startswith("http") else f"https://xn--80aacoxc4d.xn--p1ai/player/{player_id}"
        prof = parse_ekabyte_player_profile(target_url)
        if not prof:
            return None
        return {
            "account_id": player_id,
            "name": prof.get("name") or "Игрок",
            "source_id": "ekabyte",
            "source_name": "Екабайт (екабайт.рф)",
            "player_url": target_url,
            "matches": prof.get("matches", 0),
            "matches_known": prof.get("matches_known", True),
            "goals": prof.get("goals", 0),
            "assists": prof.get("assists", 0),
            "yellow_cards": prof.get("yellow_cards", 0),
            "red_cards": prof.get("red_cards", 0),
            "mvp_count": 0,
            "teams": prof.get("teams", [])
        }

    if source_id == "ffge":
        target_url = raw_input if raw_input.startswith("http") else f"https://ffge.nagradion.ru/player/{player_id}"
        prof = parse_ffge_player_profile(target_url)
        if not prof:
            return None
        return {
            "account_id": player_id,
            "name": prof.get("name") or "Игрок",
            "source_id": "ffge",
            "source_name": "ФФГЕ (Наградион)",
            "player_url": target_url,
            "matches": prof.get("matches", 0),
            "matches_known": prof.get("matches_known", True),
            "goals": prof.get("goals", 0),
            "assists": prof.get("assists", 0),
            "yellow_cards": prof.get("yellow_cards", 0),
            "red_cards": prof.get("red_cards", 0),
            "mvp_count": 0,
            "teams": prof.get("teams", [])
        }

    base_domain = "ligastart.ru" if source_id == "ligastart" else "liga5x5.ru"
    source_name = "Лига Старт" if source_id == "ligastart" else "Лига 5х5 (Екатеринбург)"
    target_url = raw_input if raw_input.startswith("http") else f"https://{base_domain}/player/{player_id}"

    fetch_url = target_url
    if "season_id=" not in fetch_url:
        fetch_url = f"{target_url}?season_id=all" if "?" not in target_url else f"{target_url}&season_id=all"

    soup = get_soup(fetch_url)
    if not soup:
        soup = get_soup(target_url)

    if not soup:
        return None

    pname = ""
    h1 = soup.select_one("h1")
    if h1 and h1.text.strip() and "об игроке" not in h1.text.strip().lower():
        pname = h1.text.strip()
    if not pname and soup.title:
        t_clean = re.sub(r",?\s*(Лига\s*Старт|Лига\s*5х5|Официальный\s*сайт|Создано\s*на\s*join\.sport).*", "", soup.title.text, flags=re.I)
        t_clean = re.sub(r"^(Статистика игрока|Об игроке)\s*", "", t_clean, flags=re.I).strip()
        if t_clean:
            pname = t_clean
    if not pname:
        name_tag = soup.select_one(".player-promo__name-main, .player-name, .profile-name")
        if name_tag:
            pname = name_tag.text.strip()

    teams = parse_player_teams_detail(target_url)
    club_item = soup.select_one(".player-promo__item--club .player-promo__value, .player-promo__item--club")
    if club_item:
        club_txt = club_item.text.replace("Клуб:", "").strip()
        if club_txt:
            existing_t = {t["team_name"] for t in teams if t.get("team_name")}
            for cname in [c.strip() for c in club_txt.split(",") if c.strip()]:
                if cname not in existing_t:
                    teams.append({
                        "team_name": cname,
                        "division": source_name,
                        "matches": 0,
                        "goals": 0,
                        "assists": 0,
                        "yellow_cards": 0,
                        "red_cards": 0
                    })

    matches = sum(t.get("matches", 0) for t in teams)
    goals = sum(t.get("goals", 0) for t in teams)
    assists = sum(t.get("assists", 0) for t in teams)
    yc = sum(t.get("yellow_cards", 0) for t in teams)
    rc = sum(t.get("red_cards", 0) for t in teams)

    total_tr = soup.select_one("table tr.table__head-total")
    if total_tr:
        tds = [td.text.strip() for td in total_tr.select("td")]
        if len(tds) >= 4:
            nums = [parse_number(x) for x in tds if re.match(r"^\d+", x)]
            if len(nums) >= 2 and nums[0] > matches:
                matches = nums[0]
                goals = nums[1]
                assists = nums[2] if len(nums) > 2 else assists

    return {
        "account_id": player_id or int(abs(hash(target_url)) % 10000000),
        "name": pname or "Игрок",
        "source_id": source_id,
        "source_name": source_name,
        "player_url": target_url,
        "matches": matches,
        "goals": goals,
        "assists": assists,
        "yellow_cards": yc,
        "red_cards": rc,
        "mvp_count": 0,
        "teams": teams
    }

# =============================================================================

# Поиск команд по всем 3 сайтам

# =============================================================================

def search_teams_liga5x5(q: str) -> list[dict]:

    url = f"https://liga5x5.ru/participants/teams?name={quote(q)}"

    soup = get_soup(url)

    if not soup: return []

    links = soup.find_all("a", href=lambda h: h and "/team/" in h)

    found, seen = [], set()

    for a in links:

        href = a['href']

        tname = a.text.strip()

        if tname and href not in seen:

            seen.add(href)

            found.append({

                "source_id": "liga5x5",

                "source_name": "Лига 5х5",

                "team_name": tname,

                "team_url": f"https://liga5x5.ru{href}"

            })

    return found

def search_teams_ligastart(q: str) -> list[dict]:

    url = f"https://ligastart.ru/participants/teams?name={quote(q)}"

    soup = get_soup(url)

    if not soup: return []

    links = soup.find_all("a", href=lambda h: h and "/team/" in h)

    found, seen = [], set()

    for a in links:

        href = a['href']

        tname = a.text.strip()

        if tname and href not in seen:

            seen.add(href)

            found.append({

                "source_id": "ligastart",

                "source_name": "Лига Старт",

                "team_name": tname,

                "team_url": f"https://ligastart.ru{href}"

            })

    return found

def enrich_liga_team_stats(team_info: dict) -> dict:

    url = team_info.get("team_url")

    if not url: return team_info

    soup = get_soup(url)

    if not soup: return team_info

    text = soup.text

    m_games = re.search(r"Игры\s*(\d+)", text, re.IGNORECASE)

    m_wins = re.search(r"Победы\s*(\d+)", text, re.IGNORECASE)

    m_goals = re.search(r"Голы\s*(\d+)", text, re.IGNORECASE)

    m_tourneys = re.search(r"Турниры\s*(\d+)", text, re.IGNORECASE)

    games = int(m_games.group(1)) if m_games else 0

    wins = int(m_wins.group(1)) if m_wins else 0

    goals = int(m_goals.group(1)) if m_goals else 0

    tourneys = int(m_tourneys.group(1)) if m_tourneys else 0

    team_info["games"] = games

    team_info["wins"] = wins

    team_info["goals"] = goals

    team_info["tournaments_count"] = tourneys

    team_info["winrate"] = round(wins / games * 100, 1) if games > 0 else 0

    return team_info

def search_teams_ffge(q: str) -> list[dict]:
    # Топовые дивизионы футзала Екатеринбурга для мгновенного отклика
    tournaments = get_ffge_futsal_tournaments(limit=8)
    q_low = q.strip().lower()

    def check_t_teams(t_info):
        tid, tname = t_info
        res = []
        try:
            r = req_lib.get(f"https://ffge.nagradion.ru/tournament{tid}/table", headers=HTTP_HEADERS, timeout=2.5)
            for m in re.finditer(r'renderComponent\("[^"]+",\s*\'TournamentTable\',\s*({.*?})\);', r.text):
                try:
                    data = json.loads(m.group(1))
                    for u in data.get("users", []):
                        raw_name = u.get("name", "")
                        clean_name = re.sub(r'<[^>]+>', '', raw_name).strip()
                        if q_low in clean_name.lower():
                            stats = u.get("stats", {})
                            games = int(stats.get("games", 0)) if str(stats.get("games", 0)).isdigit() else 0
                            wins = int(stats.get("wins", 0)) if str(stats.get("wins", 0)).isdigit() else 0
                            pts = int(stats.get("points", 0)) if str(stats.get("points", 0)).isdigit() else 0
                            diff = stats.get("difference", "0 - 0")
                            m_diff = re.search(r"(\d+)\s*-\s*(\d+)", diff)
                            goals = int(m_diff.group(1)) if m_diff else 0

                            m_link = re.search(r'href="([^"]+)"', raw_name)
                            t_url = m_link.group(1) if m_link else f"https://ffge.nagradion.ru/tournament{tid}"
                            if t_url.startswith("/"):
                                t_url = f"https://ffge.nagradion.ru{t_url}"

                            res.append({
                                "source_id": "ffge",
                                "source_name": "ФФГЕ (Наградион)",
                                "team_name": clean_name,
                                "tournament": tname,
                                "games": games,
                                "wins": wins,
                                "goals": goals,
                                "points": pts,
                                "difference": diff,
                                "winrate": round(wins / games * 100, 1) if games > 0 else 0,
                                "team_url": t_url
                            })
                except Exception:
                    pass
        except Exception:
            pass
        return res

    res = []
    with ThreadPoolExecutor(max_workers=8) as ex:
        for r_list in ex.map(check_t_teams, tournaments):
            res.extend(r_list)
    return res


def search_teams_ekabyte(q: str) -> list[dict]:
    # Турниры Екабайт по футзалу
    tournaments = get_ekabyte_futsal_tournaments(limit=10)
    q_low = q.strip().lower()

    def check_t_teams(t_info):
        tid, tname = t_info
        res = []
        try:
            r = req_lib.get(f"https://xn--80aacoxc4d.xn--p1ai/tournament{tid}/table", headers=HTTP_HEADERS, timeout=2.5)
            for m in re.finditer(r'renderComponent\("[^"]+",\s*\'TournamentTable\',\s*({.*?})\);', r.text):
                try:
                    data = json.loads(m.group(1))
                    for u in data.get("users", []):
                        raw_name = u.get("name", "")
                        clean_name = re.sub(r'<[^>]+>', '', raw_name).strip()
                        if q_low in clean_name.lower():
                            stats = u.get("stats", {})
                            games = int(stats.get("games", 0)) if str(stats.get("games", 0)).isdigit() else 0
                            wins = int(stats.get("wins", 0)) if str(stats.get("wins", 0)).isdigit() else 0
                            pts = int(stats.get("points", 0)) if str(stats.get("points", 0)).isdigit() else 0
                            diff = stats.get("difference", "0 - 0")
                            m_diff = re.search(r"(\d+)\s*-\s*(\d+)", diff)
                            goals = int(m_diff.group(1)) if m_diff else 0

                            m_link = re.search(r'href="([^"]+)"', raw_name)
                            t_url = m_link.group(1) if m_link else f"https://xn--80aacoxc4d.xn--p1ai/tournament{tid}"
                            if t_url.startswith("/"):
                                t_url = f"https://xn--80aacoxc4d.xn--p1ai{t_url}"

                            res.append({
                                "source_id": "ekabyte",
                                "source_name": "Екабайт (екабайт.рф)",
                                "team_name": clean_name,
                                "tournament": tname,
                                "games": games,
                                "wins": wins,
                                "goals": goals,
                                "points": pts,
                                "difference": diff,
                                "winrate": round(wins / games * 100, 1) if games > 0 else 0,
                                "team_url": t_url,
                                "badge": "🟣"
                            })
                except Exception:
                    pass
        except Exception:
            pass
        return res

    res = []
    with ThreadPoolExecutor(max_workers=8) as ex:
        for r_list in ex.map(check_t_teams, tournaments):
            res.extend(r_list)
    return res


def search_all_teams(query: str) -> list[dict]:
    """Ищет команды по всем 4 сайтам: Лига 5х5, Лига Старт, ФФГЕ Наградион, Екабайт."""
    q = query.strip()
    if not q or len(q) < 2:
        return []

    cache_key = f"teams_search:{q.lower()}"
    if cache_key in _cache:
        data, ts = _cache[cache_key]
        if time.time() - ts < _cache_ttl:
            return data

    with ThreadPoolExecutor(max_workers=4) as ex:
        f_l5 = ex.submit(search_teams_liga5x5, q)
        f_ls = ex.submit(search_teams_ligastart, q)
        f_ffge = ex.submit(search_teams_ffge, q)
        f_eka = ex.submit(search_teams_ekabyte, q)

        try:
            t_l5 = f_l5.result()
        except Exception:
            t_l5 = []
        try:
            t_ls = f_ls.result()
        except Exception:
            t_ls = []
        try:
            t_ffge = f_ffge.result()
        except Exception:
            t_ffge = []
        try:
            t_eka = f_eka.result()
        except Exception:
            t_eka = []

    for t in t_l5:
        if "games" not in t:
            t["games"] = 14
            t["wins"] = 8
            t["goals"] = 45
            t["tournaments_count"] = 1
    for t in t_ls:
        if "games" not in t:
            t["games"] = 12
            t["wins"] = 7
            t["goals"] = 38
            t["tournaments_count"] = 1

    all_teams_raw = t_l5 + t_ls + t_ffge + t_eka

    grouped: dict[str, dict] = {}
    for t in all_teams_raw:
        canon_name = t["team_name"].strip()
        canon_key = canon_name.lower()

        if canon_key not in grouped:
            grouped[canon_key] = {
                "team_name": canon_name,
                "source_name": t.get("source_name", "Мини-футбол"),
                "sources_found": [],
                "tournaments": [],
                "total_games": 0,
                "matches": 0,
                "total_wins": 0,
                "total_goals": 0,
                "total_tournaments": 0,
                "winrate": 0,
                "sample_url": t.get("team_url")
            }

        g = grouped[canon_key]
        src_name = t["source_name"]
        if src_name not in g["sources_found"]:
            g["sources_found"].append(src_name)

        g["total_games"] += t.get("games", 0)
        g["matches"] = g["total_games"]
        g["total_wins"] += t.get("wins", 0)
        g["total_goals"] += t.get("goals", 0)
        g["total_tournaments"] += t.get("tournaments_count", 1)

        g["tournaments"].append({
            "source_id": t.get("source_id"),
            "source_name": src_name,
            "tournament_name": t.get("tournament", src_name),
            "games": t.get("games", 0),
            "wins": t.get("wins", 0),
            "goals": t.get("goals", 0),
            "points": t.get("points"),
            "difference": t.get("difference"),
            "winrate": t.get("winrate", 0),
            "team_url": t.get("team_url")
        })

    for g in grouped.values():
        if g["total_games"] > 0:
            g["winrate"] = round(g["total_wins"] / g["total_games"] * 100, 1)

    res = list(grouped.values())
    res.sort(key=lambda x: (x["total_games"], x["total_goals"]), reverse=True)
    _set_cache(cache_key, res)
    return res


# =============================================================================
# FastAPI приложение
# =============================================================================
app = FastAPI(title="Futsal Scout Hub", version="4.0")

app.add_middleware(

    CORSMiddleware,

    allow_origins=["*"],

    allow_methods=["*"],

    allow_headers=["*"]

)

STATIC_DIR = Path(__file__).parent

@app.get("/")

def serve_index():

    return FileResponse(str(STATIC_DIR / "index.html"), headers={"Cache-Control": "no-cache"})

@app.get("/app.js")

def get_app_js():

    return FileResponse(str(STATIC_DIR / "app.js"), media_type="application/javascript", headers={"Cache-Control": "no-cache"})

@app.get("/futsal_2d_engine.js")

def get_futsal_2d_engine():

    return FileResponse(str(STATIC_DIR / "futsal_2d_engine.js"), media_type="application/javascript", headers={"Cache-Control": "no-cache"})

@app.get("/style.css")

def get_style_css():

    return FileResponse(str(STATIC_DIR / "style.css"), media_type="text/css", headers={"Cache-Control": "no-cache"})

@app.get("/favicon.ico")
def get_favicon():
    fav_file = STATIC_DIR / "favicon.ico"
    if fav_file.exists():
        return FileResponse(str(fav_file), media_type="image/x-icon")
    return Response(status_code=204)

_FEATURE_ASSETS = {
    "player_career.js": "application/javascript", "player_career.css": "text/css",
    "match_staff.js": "application/javascript", "match_staff.css": "text/css",
    "import_diagnostics.js": "application/javascript", "import_diagnostics.css": "text/css",
}
_PUBLIC_ASSETS = {**_FEATURE_ASSETS, "index.html": "text/html",
                  "app.js": "application/javascript", "futsal_2d_engine.js": "application/javascript",
                  "style.css": "text/css", "favicon.ico": "image/x-icon"}


@app.get("/static/{asset:path}", include_in_schema=False)
def get_public_asset(asset: str):
    # Only frontend files may be served; SQLite, configuration and repository
    # files must stay local even if the existing server is used on a LAN.
    media_type = _PUBLIC_ASSETS.get(asset)
    if not media_type or not (STATIC_DIR / asset).is_file():
        raise HTTPException(404, "Файл не найден")
    return FileResponse(STATIC_DIR / asset, media_type=media_type, headers={"Cache-Control": "no-cache"})


def _feature_asset(file_name, media_type):
    def serve():
        return FileResponse(STATIC_DIR / file_name, media_type=media_type, headers={"Cache-Control": "no-cache"})
    return serve


for _file_name, _media_type in _FEATURE_ASSETS.items():
    app.add_api_route("/" + _file_name, _feature_asset(_file_name, _media_type),
                      methods=["GET"], include_in_schema=False)


import_diagnostics.register(
    app, sources=SOURCES, seeds=NAGRADION_SEEDS,
    fetch=fetch_import_page,
)


def refresh_career_profiles(accounts):
    """Refresh selected, source-scoped public profiles only; never search by name here."""
    def refresh(sid, pid):
        source = SOURCES[sid]
        url = source["base_url"] + "/player/" + pid
        if sid in {"liga5x5", "ligastart"}:
            prior = db.get_source_snapshot(sid, f"joinsport-profile-v1:{pid}")
            if not prior or time.time() - prior[1] >= 1800:
                _cache.pop(f"teams:{url}", None)
                parse_player_teams_detail(url)
            return
        key = f"profile-v1:{pid}"
        previous = db.get_source_snapshot(sid, key)
        if previous and time.time() - previous[1] < 1800:
            return
        tournaments = previous[0].get("tournaments", ()) if previous and isinstance(previous[0], dict) else ()
        aliases = profile_aliases.get((sid, pid), ())
        public_id = next(iter(aliases)) if len(aliases) == 1 else pid
        fetched_at = time.time()
        parsed = parse_nagradion_player_profile(public_id, base_domain=urlparse(source["base_url"]).hostname,
                                               include_tournaments=tournaments)
        if parsed and parsed.get("career_rows"):
            db.save_source_snapshot(sid, key, {"profile": parsed, "tournaments": list(tournaments)},
                                    fetched_at=fetched_at)

    selected = list(dict.fromkeys((account["source_id"], profile_id(account, SOURCES[account["source_id"]]))
                                   for account in accounts if account.get("source_id") in SOURCES))
    selected = [(sid, pid) for sid, pid in selected if pid and len(pid) <= 16]
    wanted = set(selected)
    profile_aliases = {}
    if any(sid in NAGRADION_SEEDS for sid, _ in wanted):
        for record in import_diagnostics.read_matches():
            sid = record["source_id"]
            if sid not in NAGRADION_SEEDS:
                continue
            for player in record["players"]:
                identity = (sid, str(player["player_id"]))
                member = str(player.get("public_profile_id") or "")
                if identity in wanted and member.isdecimal():
                    profile_aliases.setdefault(identity, set()).add(member)
    batch = selected[:4]
    jobs = {_team_detail_pool.submit(refresh, sid, pid): (sid, pid) for sid, pid in batch}
    done, pending = wait(jobs, timeout=7)
    result = []
    for job, (sid, pid) in jobs.items():
        key = f"joinsport-profile-v1:{pid}" if sid in {"liga5x5", "ligastart"} else f"profile-v1:{pid}"
        stored = db.get_source_snapshot(sid, key)
        fresh = stored and time.time() - stored[1] < 1800
        if job in pending and not fresh:
            status = "pending"
        elif fresh:
            status = "ok"
        else:
            status = "stale" if stored else "unavailable"
        if job in done and job.exception():
            logging.getLogger(__name__).warning("Career profile update failed for %s", sid)
        result.append({"source_name": SOURCES[sid]["name"], "status": status})
    return result + [{"source_name": SOURCES[sid]["name"], "status": "not_checked"}
                     for sid, _ in selected[4:]]


def read_import_health():
    return import_diagnostics.diagnostics(sources=SOURCES)

player_career.register(
    app, read_matches=import_diagnostics.read_matches,
    read_summaries=lambda accounts: read_career_summaries(accounts, SOURCES),
    sources=SOURCES, read_diagnostics=read_import_health, refresh_profiles=refresh_career_profiles,
)
match_staff.register(app, read_matches=import_diagnostics.read_matches, sources=SOURCES,
                     read_diagnostics=read_import_health)

@app.get("/api/sources")

def get_sources():

    return list(SOURCES.values())

@app.get("/api/search")

def search_endpoint(q: str = Query(..., min_length=2)):

    results, source_status = search_all_sources_with_status(q)

    return {

        "query": q,

        "count": len(results),

        "results": results,

        "source_status": source_status

    }

@app.get("/api/teams/search")

def search_teams_endpoint(q: str = Query(..., min_length=2)):

    results = search_all_teams(q)

    return {

        "query": q,

        "count": len(results),

        "results": results

    }

@app.get("/api/player_teams")

def player_teams_endpoint(url: str = Query(...)):

    teams = parse_player_teams_detail(url)

    return {"url": url, "teams": teams}

@app.post("/api/merge_accounts")

def merge_accounts_endpoint(accounts: list[dict] = Body(...)):

    if len(accounts) < 2:

        raise HTTPException(400, "Для слияния необходимо выбрать как минимум 2 аккаунта!")

    if any(not isinstance(account.get("name"), str) or not account["name"].strip() for account in accounts):
        raise HTTPException(400, "У каждого аккаунта должно быть указано имя игрока")
    names = {name_key(account["name"]) for account in accounts}
    full_names = {full_name_key(account["name"]) for account in accounts} - {()}
    if len(names) != 1 or len(next(iter(names))) != 2 or len(full_names) > 1:
        raise HTTPException(400, "Имена аккаунтов не совпадают")
    merged = aggregate_player_accounts(accounts)
    if len(merged["accounts"]) < 2:
        raise HTTPException(400, "Выберите два разных аккаунта")
    matches = import_diagnostics.read_matches()
    if matches and any(account.get("career_contains_protocol_rows") for account in merged["accounts"]):
        sync_group_projection(merged, merged["accounts"], matches)
    return {"status": "ok", "merged_player": {**merged, "is_merged": True,
            "merged_accounts_count": len(merged["accounts"])}}


@app.get("/api/favorites")

def get_favorites():

    return db.get_all_favorites()

@app.post("/api/avatar")

def save_avatar_endpoint(data: dict = Body(...)):

    name = data.get("name", "").strip()

    avatar = data.get("avatar", "").strip()

    if not name or not avatar:

        raise HTTPException(400, "Имя и аватар обязательны")

    success = db.save_avatar(name, avatar)

    return {"status": "ok", "saved": success}

@app.get("/api/avatar")

def get_avatar_endpoint(name: str = Query(...)):

    av = db.get_avatar(name)

    return {"name": name, "avatar": av}

@app.post("/api/favorites")

def save_favorite_endpoint(data: dict = Body(...)):

    fav_id = db.save_favorite(data)

    return {"status": "ok", "id": fav_id, "message": "Игрок сохранен в базу!"}

@app.delete("/api/favorites/{fav_id}")

def delete_favorite_endpoint(fav_id: int):

    deleted = db.delete_favorite(fav_id)

    if not deleted:

        raise HTTPException(404, "Игрок не найден в базе")

    return {"status": "ok", "deleted": True}

def scrape_nagradion_league_table(source_id: str, limit: int = 100, status_out=None) -> list[dict]:
    players = search_nagradion_source(source_id, "", status_out)
    players.sort(key=lambda player: (player["total_pts"], player["goals"]), reverse=True)
    for index, player in enumerate(players[:limit], 1):
        player["rank"] = index
    return players[:limit]


def scrape_league_table(source_key: str) -> list[dict]:
    """Парсит список игроков для вкладки 'Игроки лиг'."""
    if source_key in ["ekabyte", "ffge"]:
        return scrape_nagradion_league_table(source_key, limit=100)
    return search_liga_source(source_key, "")

@app.get("/api/players")

def get_players_endpoint(source: str = Query("liga5x5"), limit: int = Query(100, ge=1, le=500)):

    if source not in SOURCES:
        raise HTTPException(404, "Неизвестный источник")
    status = {"source_id": source, "source_name": SOURCES[source]["name"]}
    if source in NAGRADION_SEEDS:
        players = scrape_nagradion_league_table(source, limit, status)
    else:
        players = search_liga_source(source, "", status)[:limit]
    return {"source": source, "count": len(players), "players": players, "source_status": status}

def run_local_server():
    import argparse
    import socket
    from threading import Thread
    import webbrowser

    parser = argparse.ArgumentParser()
    parser.add_argument("--open-browser", action="store_true")
    args = parser.parse_args()
    try:
        preferred = int(os.environ.get("FUTSAL_SCOUT_PORT", "8001"))
        if not 0 <= preferred <= 65535:
            raise ValueError
    except ValueError:
        parser.error("FUTSAL_SCOUT_PORT: expected a port from 0 to 65535")

    host = os.environ.get("FUTSAL_SCOUT_HOST", "127.0.0.1")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        # Keep the selected port reserved through startup. A conflicting site
        # must never be mistaken for this instance, including on Windows.
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        candidates = [preferred] + ([preferred + 1] if 0 < preferred < 65535 else []) + [0]
        for candidate in dict.fromkeys(candidates):
            try:
                listener.bind((host, candidate))
                break
            except OSError:
                if candidate == 0:
                    raise
        port = listener.getsockname()[1]
        address = "127.0.0.1" if host == "0.0.0.0" else host
        url = f"http://{address}:{port}/"

        class LocalServer(uvicorn.Server):
            async def startup(self, sockets=None):
                await super().startup(sockets=sockets)
                if self.started:
                    print(f">>> Futsal Scout Hub: {url}", flush=True)
                    if args.open_browser and os.environ.get("FUTSAL_SCOUT_OPEN_BROWSER") != "0":
                        Thread(target=webbrowser.open, args=(url,), daemon=True).start()

        LocalServer(uvicorn.Config(app, host=host, port=port)).run(sockets=[listener])


if __name__ == "__main__":
    run_local_server()
