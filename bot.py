# -*- coding: utf-8 -*-
"""
Futsal Scout Hub — Telegram Bot (v1.0)
Интерактивный скаут-бот для любительского футзала 5х5 (Екатеринбург: Лига 5х5, Лига Старт, ФФГЕ).
Генерация PNG-карточек, загрузка фото в общую БД, дуэли 1х1, досье команд и inline-режим.
"""

import asyncio
import base64
import html
import io
import logging
import os
import random
import socket
import sys
import urllib.request
from typing import Dict, List, Optional, Tuple

import aiohttp
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InputMediaPhoto,
    InputTextMessageContent,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from dotenv import load_dotenv
from PIL import Image

import card_generator as cg
import db
import server

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("futsal_bot")

router = Router()

# Краткоживущий кэш карточек для компактных callback_data (< 64 байт)
PLAYER_CACHE: Dict[str, dict] = {}
_CACHE_COUNTER = 0

POPULAR_TEAMS = ["Солянка", "Синара-ВИЗ", "Полином", "Спартак", "Кедр", "Уралхиммаш"]
RANDOM_QUERIES = ["Решетов", "Ершов", "Иванов", "Смирнов", "Петров", "Козлов", "Соколов", "Попов"]


class BotStates(StatesGroup):
    waiting_player_search = State()
    waiting_team_search = State()
    waiting_duel_p1 = State()
    waiting_duel_p2 = State()
    waiting_avatar_upload = State()
    waiting_account_link = State()


def _register_session_player(player_obj: dict, pos: str = "ALA", src: str = "all") -> str:
    global _CACHE_COUNTER
    _CACHE_COUNTER += 1
    pid = f"p{_CACHE_COUNTER}"
    # Ограничиваем память кэша
    if len(PLAYER_CACHE) > 500:
        oldest = next(iter(PLAYER_CACHE))
        PLAYER_CACHE.pop(oldest, None)
    PLAYER_CACHE[pid] = {
        "player": player_obj,
        "pos": pos,
        "src": src,
    }
    return pid


def _matches(stats: dict, field: str = "matches"):
    return stats.get(field) if stats.get("matches_known") is not False else None


def _assists(stats: dict, field: str = "assists"):
    return stats.get(field) if stats.get("assists_known") is not False else None


def _stat_label(value):
    return value if value is not None else "—"


def _extract_stats_for_source(player_obj: dict, src: str = "all") -> Tuple[dict, str, str]:
    """
    Возвращает (raw_numbers_dict, team_label, league_label) для выбранного источника ('all' или source_id).
    """
    sources_data = player_obj.get("sources_data") or {}
    all_teams = player_obj.get("all_teams") or {}

    if src != "all" and src in sources_data:
        sd = sources_data[src]
        raw = {
            "matches": _matches(sd),
            "goals": sd.get("goals", 0),
            "assists": _assists(sd),
            "yc": sd.get("yellow_cards", 0),
            "rc": sd.get("red_cards", 0),
            "mvp": sd.get("mvp_count", 0),
        }
        league_label = sd.get("source_name", src)
        # Пытаемся подобрать команду именно из этого источника
        acc_teams = []
        for acc in player_obj.get("accounts", []):
            if acc.get("source_id") == src:
                for t in acc.get("teams", []):
                    if t.get("team_name") and t["team_name"] not in acc_teams:
                        acc_teams.append(t["team_name"])
        if not acc_teams:
            s_title = str(sd.get("source_name", "")).lower()
            for tname, tinfo in all_teams.items():
                div = str(tinfo.get("division", "")).lower()
                if (src in div) or (s_title and (s_title in div or div in s_title)):
                    if tname not in acc_teams:
                        acc_teams.append(tname)
        if acc_teams:
            team_label = acc_teams[0] + (f" (+{len(acc_teams)-1})" if len(acc_teams) > 1 else "")
        else:
            team_label = league_label
        return raw, team_label, league_label

    # Суммарно по всем лигам
    raw = {
        "matches": _matches(player_obj, "total_matches" if "total_matches" in player_obj else "matches"),
        "goals": player_obj.get("total_goals", player_obj.get("goals", 0)),
        "assists": _assists(player_obj, "total_assists" if "total_assists" in player_obj else "assists"),
        "yc": player_obj.get("total_yellow_cards", player_obj.get("yellow_cards", 0)),
        "rc": player_obj.get("total_red_cards", player_obj.get("red_cards", 0)),
        "mvp": player_obj.get("total_mvp", player_obj.get("mvp_count", 0)),
    }
    team_names = list(all_teams.keys())
    if team_names:
        team_label = team_names[0] + (f" (+{len(team_names)-1} ком.)" if len(team_names) > 1 else "")
    else:
        team_label = player_obj.get("team") or ", ".join(player_obj.get("sources_found", [])) or "5х5"

    sources_found = player_obj.get("sources_found") or []
    league_label = "Все лиги" if len(sources_found) > 1 else (sources_found[0] if sources_found else "5х5")
    return raw, team_label, league_label


def _build_main_reply_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="🪪 Найти игрока"), KeyboardButton(text="⚔️ Дуэль 1х1")],
            [KeyboardButton(text="🛡 Досье команды"), KeyboardButton(text="⭐ Избранное")],
            [KeyboardButton(text="🎲 Игрок дня"), KeyboardButton(text="❓ Помощь")],
        ],
        resize_keyboard=True,
        input_field_placeholder="Введите фамилию игрока или выберите действие...",
    )


def _build_cancel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_fsm")]]
    )


def _build_card_keyboard(pid: str, player_obj: dict, active_pos: str, active_src: str) -> InlineKeyboardMarkup:
    rows: List[List[InlineKeyboardButton]] = []

    # Ряд 1: Переключение амплуа
    pos_row = []
    for p_code in ["PIV", "ALA", "FIX", "GK"]:
        label = f"✅ {p_code}" if p_code == active_pos else p_code
        pos_row.append(InlineKeyboardButton(text=label, callback_data=f"pos:{pid}:{p_code}"))
    rows.append(pos_row)

    # Ряд 2: Переключение лиги (если найдено >1 источника)
    sources_data = player_obj.get("sources_data") or {}
    if len(sources_data) > 1:
        src_buttons = [
            InlineKeyboardButton(
                text="✅ Все лиги" if active_src == "all" else "Все лиги",
                callback_data=f"src:{pid}:all",
            )
        ]
        short_names = {"liga5x5": "Лига 5х5", "ligastart": "Старт", "ffge": "ФФГЕ", "ekabyte": "Екабайт"}
        for s_key in sources_data:
            s_title = short_names.get(s_key, s_key)
            lbl = f"✅ {s_title}" if active_src == s_key else s_title
            src_buttons.append(InlineKeyboardButton(text=lbl, callback_data=f"src:{pid}:{s_key}"))
        for i in range(0, len(src_buttons), 3):
            rows.append(src_buttons[i:i+3])

    # Ряд 3: Детали и фото
    acc_count = len(player_obj.get("accounts") or [])
    det_label = f"📊 {acc_count} акк. и команды" if acc_count > 1 else "📊 Аккаунты и команды"
    rows.append([
        InlineKeyboardButton(text=det_label, callback_data=f"det:{pid}"),
        InlineKeyboardButton(text="📸 Сменить фото", callback_data=f"ava:{pid}"),
    ])

    # Ряд 4: Слияние и избранное
    rows.append([
        InlineKeyboardButton(text="🔗 Слить / привязать акк.", callback_data=f"linkacc:{pid}"),
        InlineKeyboardButton(text="⭐ В избранное", callback_data=f"fav:{pid}"),
    ])

    # Ряд 5: Игровые действия
    rows.append([
        InlineKeyboardButton(text="⚔️ Вызвать на дуэль", callback_data=f"duel1:{pid}"),
    ])

    return InlineKeyboardMarkup(inline_keyboard=rows)


def _format_source_warnings(source_status: dict | None) -> str:
    if not source_status:
        return ""
    failed = [info for info in source_status.values() if isinstance(info, dict) and not info.get("ok")]
    if not failed:
        return ""
    lines = ["⚠️ <b>Статус загрузки лиг:</b>"]
    for info in failed:
        sname = html.escape(info.get("source_name") or info.get("source_id") or "Лига")
        if info.get("refreshing"):
            message = "статистика обновляется"
        elif info.get("stale"):
            message = "показаны данные последней доступной загрузки"
        elif info.get("blocked"):
            message = "источник ограничил запросы"
        else:
            message = "часть данных недоступна"
        lines.append(f"• {sname}: {message}")
    return "\n".join(lines)


def _find_matching_favorites(query: str, favs: list[dict]) -> list[dict]:
    q_tokens = server.normalize_name_for_match(query).split()
    if not q_tokens:
        return []
    matched = []
    for fav in favs:
        fname_norm = server.normalize_name_for_match(fav.get("name", ""))
        if all(tok in fname_norm for tok in q_tokens):
            matched.append(fav)
    return matched


def _render_card_and_caption(pid: str) -> Tuple[bytes, str, InlineKeyboardMarkup]:
    entry = PLAYER_CACHE[pid]
    player_obj = entry["player"]
    pos = entry["pos"]
    src = entry["src"]

    raw, team_label, league_label = _extract_stats_for_source(player_obj, src)
    stats = cg.calculate_futsal_stats(
        matches=raw["matches"],
        goals=raw["goals"],
        assists=raw["assists"],
        yc=raw["yc"],
        rc=raw["rc"],
        mvp=raw["mvp"],
        pos=pos,
    )

    name = player_obj.get("full_name") or player_obj.get("name") or "Игрок"
    avatar = player_obj.get("avatar") or db.get_avatar(player_obj.get("name", name))

    png_bytes = cg.render_player_card_png(
        name=name,
        team=team_label,
        pos=pos,
        stats=stats,
        avatar_str=avatar,
        league_label=league_label,
    )

    sources_text = html.escape(", ".join(player_obj.get("sources_found", [])) or league_label)
    sources_data = player_obj.get("sources_data") or {}
    accounts = player_obj.get("accounts") or []
    breakdown_lines = []
    if src == "all" and len(sources_data) >= 1:
        for sd in sources_data.values():
            if not isinstance(sd, dict):
                continue
            sname = sd.get("source_name") or sd.get("source_id") or ""
            if sname:
                breakdown_lines.append(
                    f"  • {html.escape(sname)}: <b>{_stat_label(_matches(sd, 'matches'))}</b>и, "
                    f"<b>{sd.get('goals', 0)}</b>г + <b>{sd.get('assists', 0)}</b>п"
                )
    breakdown_block = ("\n" + "\n".join(breakdown_lines)) if breakdown_lines else ""
    warn_block = _format_source_warnings(player_obj.get("_source_status"))
    warn_suffix = ("\n\n" + warn_block) if warn_block else ""

    merge_notice = f"\n🔗 <i>Объединено аккаунтов:</i> <b>{len(accounts)}</b>" if len(accounts) > 1 else ""

    protocol_matches = (sources_data[src] if src in sources_data else player_obj).get("protocol_matches", 0)
    protocol_label = f" | В протоколах: <b>{protocol_matches}</b>" if protocol_matches else ""
    caption = (
        f"🪪 <b>{html.escape(name)}</b> — <b>{_stat_label(stats['ovr'])} {pos}</b>\n"
        f"👕 Клуб: <b>{html.escape(team_label)}</b>\n"
        f"🏆 Лиги: <i>{sources_text}</i>{merge_notice}{breakdown_block}\n\n"
        f"⚽ Матчи: <b>{_stat_label(stats['matches'])}</b>{protocol_label} | 🥅 Голы: <b>{stats['goals']}</b> | 🎯 Пасы: <b>{_stat_label(stats['assists'])}</b>\n"
        f"🟨 ЖК: <b>{stats['yc']}</b>  |  🟥 КК: <b>{stats['rc']}</b>  |  🏅 MVP: <b>{stats['mvp']}</b>"
        f"{warn_suffix}\n\n"
        f"👇 <i>Кнопками ниже можно менять амплуа, лигу или привязать ещё аккаунт:</i>"
    )
    if len(caption) > 1000:
        caption = caption[:997] + "…"
    kb = _build_card_keyboard(pid, player_obj, pos, src)
    return png_bytes, caption, kb


def _favorite_to_player_obj(fav: dict) -> dict:
    """Преобразует запись из таблицы favorites SQLite в формат игрока."""
    raw_sd = fav.get("sources_data") or {}
    if isinstance(raw_sd, dict) and ("sources" in raw_sd or "teams" in raw_sd):
        sources_data = raw_sd.get("sources") if isinstance(raw_sd.get("sources"), dict) else {}
        all_teams = raw_sd.get("teams") if isinstance(raw_sd.get("teams"), dict) else {}
        accounts = raw_sd.get("accounts") if isinstance(raw_sd.get("accounts"), list) else []
    elif isinstance(raw_sd, dict):
        sources_data = {
            k: v for k, v in raw_sd.items()
            if isinstance(v, dict) and ("matches" in v or "source_name" in v)
        }
        all_teams = {}
        accounts = []
    else:
        sources_data, all_teams, accounts = {}, {}, []

    if not all_teams and fav.get("team"):
        for tname in [x.strip() for x in str(fav["team"]).split(",") if x.strip()]:
            all_teams[tname] = {"team_name": tname, "matches": fav.get("matches", 0), "goals": fav.get("goals", 0), "assists": fav.get("assists", 0)}

    sources_found = [
        v.get("source_name", k) for k, v in sources_data.items() if isinstance(v, dict)
    ] or ["Избранное (база сайта)"]

    if not accounts and sources_data:
        for sid, sval in sources_data.items():
            if isinstance(sval, dict):
                accounts.append({
                    "account_id": sval.get("player_url") or sid,
                    "source_id": sid,
                    "source_name": sval.get("source_name", sid),
                    "player_url": sval.get("player_url", ""),
                    "matches": sval.get("matches", 0),
                    "matches_known": server.match_count_known(sval),
                    "goals": sval.get("goals", 0),
                    "assists": sval.get("assists", 0),
                    "yellow_cards": sval.get("yellow_cards", 0),
                    "red_cards": sval.get("red_cards", 0),
                    "mvp_count": sval.get("mvp_count", 0),
                    "teams": []
                })

    saved_name = fav.get("name", "")
    full_name = (raw_sd.get("full_name") if isinstance(raw_sd, dict) else None) or saved_name
    return {
        "name": saved_name,
        "full_name": full_name,
        "position": fav.get("position", "ALA"),
        "team": fav.get("team", ""),
        "avatar": fav.get("avatar", ""),
        "total_matches": fav.get("matches"),
        "matches_known": fav.get("matches") is not None,
        "total_goals": fav.get("goals", 0),
        "total_assists": fav.get("assists"),
        "assists_known": fav.get("assists") is not None,
        "total_yellow_cards": fav.get("yellow_cards", 0),
        "total_red_cards": fav.get("red_cards", 0),
        "total_mvp": fav.get("mvp_count", 0),
        "sources_data": sources_data,
        "sources_found": sources_found,
        "all_teams": all_teams,
        "accounts": [{**account, "name": account.get("name") or full_name}
                     for account in accounts if isinstance(account, dict)],
    }


def _simulate_duel_text(p1: dict, pos1: str, p2: dict, pos2: str) -> str:
    raw1, team1, _ = _extract_stats_for_source(p1, "all")
    raw2, team2, _ = _extract_stats_for_source(p2, "all")
    if not raw1["matches"] or not raw2["matches"] or raw1["assists"] is None or raw2["assists"] is None:
        return "Для дуэли нужны данные о сыгранных матчах и голевых передачах обоих игроков."
    s1 = cg.calculate_futsal_stats(**raw1, pos=pos1)
    s2 = cg.calculate_futsal_stats(**raw2, pos=pos2)

    n1 = html.escape(p1.get("full_name") or p1.get("name") or "Игрок 1")
    n2 = html.escape(p2.get("full_name") or p2.get("name") or "Игрок 2")

    def cmp_row(title: str, v1: int, v2: int) -> str:
        m1 = "🟢" if v1 > v2 else ("🟡" if v1 == v2 else "▫️")
        m2 = "🟢" if v2 > v1 else ("🟡" if v1 == v2 else "▫️")
        return f"{m1} <b>{v1}</b> — <i>{title}</i> — <b>{v2}</b> {m2}"

    # Симуляция 3 раундов «В коробку!» (Panna Cage)
    score1, score2 = 0, 0
    rounds_log = []
    moves = [
        "проброс в «домик» (панна!)",
        "резкий уход на замахе под левую",
        "финт Зидана у борта коробки",
        "удар шведой в ближнюю девятку",
        "перехват и молниеносный выход 1-в-0",
    ]
    for r in range(1, 4):
        p1_pow = s1["ovr"] * 0.55 + s1["fin"] * 0.25 + s1["thr"] * 0.20 + random.uniform(-10, 10)
        p2_pow = s2["ovr"] * 0.55 + s2["fin"] * 0.25 + s2["thr"] * 0.20 + random.uniform(-10, 10)
        move = random.choice(moves)
        if p1_pow >= p2_pow:
            score1 += 1
            rounds_log.append(f"• Раунд {r}: <b>{n1}</b> решает эпизод — {move}!")
        else:
            score2 += 1
            rounds_log.append(f"• Раунд {r}: <b>{n2}</b> берет верх — {move}!")

    winner = n1 if score1 > score2 else n2
    return (
        f"⚔️ <b>ДУЭЛЬ 1х1 «В КОРОБКУ!»</b>\n\n"
        f"🔵 <b>{n1}</b> ({pos1}, {html.escape(team1)})\n"
        f"🔴 <b>{n2}</b> ({pos2}, {html.escape(team2)})\n\n"
        f"📊 <b>Сравнение характеристик:</b>\n"
        f"{cmp_row('OVR (Общий)', s1['ovr'], s2['ovr'])}\n"
        f"{cmp_row('FIN (Голы)', s1['fin'], s2['fin'])}\n"
        f"{cmp_row('VIS (Пасы)', s1['vis'], s2['vis'])}\n"
        f"{cmp_row('IMP (Влияние)', s1['imp'], s2['imp'])}\n"
        f"{cmp_row('THR (Угроза)', s1['thr'], s2['thr'])}\n"
        f"{cmp_row('DISC (Дисциплина)', s1['disc'], s2['disc'])}\n"
        f"{cmp_row('EXP (Опыт)', s1['exp'], s2['exp'])}\n\n"
        f"🏟 <b>Хроника коробки (3 раунда):</b>\n"
        + "\n".join(rounds_log)
        + f"\n\n🏆 <b>Итог: {score1}:{score2} — побеждает {winner}!</b>"
    )


async def _search_and_send_player(target_msg: Message, query: str):
    q = query.strip()
    if len(q) < 2:
        await target_msg.answer("⚠️ Введите минимум 2 буквы фамилии или имени (например: <code>Решетов</code>).")
        return

    wait_msg = await target_msg.answer(f"🔍 Ищу <b>{html.escape(q)}</b> по всем 4 лигам (Лига 5х5, Старт, ФФГЕ, Екабайт)...")

    try:
        (players, source_status), favs = await asyncio.gather(
            asyncio.to_thread(server.search_all_sources_with_status, q),
            asyncio.to_thread(db.get_all_favorites),
        )
    except Exception as e:
        logger.exception("Ошибка поиска игрока")
        await wait_msg.edit_text(f"❌ Ошибка при опросе сайтов лиг: <code>{html.escape(str(e))}</code>")
        return

    warn_text = _format_source_warnings(source_status)
    matched_favs = _find_matching_favorites(q, favs)
    fav_profiles = [_favorite_to_player_obj(fav) for fav in matched_favs]

    for p in players:
        p["_source_status"] = source_status
        identities = {server.account_identity(account) for account in p["accounts"]} - {None}
        full_name = server.full_name_key(p["full_name"])
        matches = []
        for fav_p in fav_profiles:
            fav_name = server.full_name_key(fav_p["full_name"])
            if full_name and fav_name and full_name != fav_name:
                continue
            if identities.intersection(server.account_identity(account) for account in fav_p["accounts"]):
                matches.append(fav_p)
            elif full_name and full_name == fav_name and not p.get("merge_name_key"):
                matches.append(fav_p)
        if len(matches) == 1:
            # Автоматически обогащаем живой профиль историей аккаунтов из базы сайта
            merged_p = server.merge_player_profiles(p, matches[0])
            p.clear()
            p.update(merged_p)
            p["_source_status"] = source_status

    if not players:
        buttons: List[List[InlineKeyboardButton]] = []
        for fav in matched_favs[:5]:
            buttons.append([
                InlineKeyboardButton(
                    text=f"⭐ Из Избранного: {fav['name']} ({fav.get('matches', 0)}и, {fav.get('goals', 0)}г)"[:58],
                    callback_data=f"favopen:{fav['id']}",
                )
            ])
        buttons.append([InlineKeyboardButton(text="🔎 Попробовать другой поиск", callback_data="act_search")])
        warn_suffix = ("\n\n" + warn_text) if warn_text else ""
        fav_hint_txt = "\n\n⭐ Найдены сохранённые профили в базе сайта (кнопки ниже):" if matched_favs else ""
        await wait_msg.edit_text(
            f"😕 Игрок <b>{html.escape(q)}</b> не найден в доступных сейчас ответах лиг.\n"
            f"Попробуйте написать только фамилию (например, <code>Ершов</code>)."
            f"{warn_suffix}{fav_hint_txt}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        )
        return

    # Если найден ровно 1 игрок
    if len(players) == 1:
        p = players[0]
        pid = _register_session_player(p, pos=p.get("position", "ALA"), src="all")
        png_bytes, caption, kb = await asyncio.to_thread(_render_card_and_caption, pid)
        await wait_msg.delete()
        await target_msg.answer_photo(
            photo=BufferedInputFile(png_bytes, filename=f"{pid}.png"),
            caption=caption,
            reply_markup=kb,
        )
        return

    # Если найдено несколько игроков — показываем кнопки с указанием найденных лиг
    short_src = {"liga5x5": "5х5", "ligastart": "Старт", "ffge": "ФФГЕ", "ekabyte": "Екабайт"}
    buttons = []
    for p in players[:10]:
        pid = _register_session_player(p, pos=p.get("position", "ALA"), src="all")
        pname = p.get("full_name") or p.get("name") or "Игрок"
        m = _stat_label(_matches(p, "total_matches"))
        g = p.get("total_goals", 0)
        a = p.get("total_assists", 0)
        src_keys = list((p.get("sources_data") or {}).keys())
        src_tag = "+".join(short_src.get(k, k) for k in src_keys) if src_keys else "—"
        teams = list((p.get("all_teams") or {}).keys())
        t_hint = f" · {teams[0]}" if teams else ""
        btn_text = f"⚽ {pname} ({m}и, {g}г+{a}п) [{src_tag}]{t_hint}"
        if len(btn_text) > 58:
            btn_text = f"⚽ {pname} ({m}и, {g}г+{a}п) [{src_tag}]"
        if len(btn_text) > 58:
            btn_text = btn_text[:56] + "…"
        buttons.append([InlineKeyboardButton(text=btn_text, callback_data=f"pick:{pid}")])

    if matched_favs:
        for fav in matched_favs[:3]:
            fav_norm = server.normalize_name_for_match(fav.get("name", ""))
            already_in = any(server.normalize_name_for_match(p.get("name", "")) == fav_norm for p in players)
            if not already_in:
                buttons.append([
                    InlineKeyboardButton(
                        text=f"⭐ База сайта: {fav['name']} ({fav.get('matches', 0)}и, {fav.get('goals', 0)}г)"[:58],
                        callback_data=f"favopen:{fav['id']}",
                    )
                ])

    warn_block = ("\n\n" + warn_text) if warn_text else ""
    extra_hint = f"\n<i>Показаны первые 10 из {len(players)} — уточните имя при необходимости.</i>" if len(players) > 10 else ""
    await wait_msg.edit_text(
        f"🔎 По запросу <b>«{html.escape(q)}»</b> найдено игроков: <b>{len(players)}</b>.\n"
        f"Выберите нужный профиль:{extra_hint}{warn_block}",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


# =============================================================================
# ОБРАБОТЧИКИ КОМАНД И ГЛАВНОГО МЕНЮ
# =============================================================================

@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    quick_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔥 Показать карточку: Решетов Александр", callback_data="demo_reshetov")],
            [
                InlineKeyboardButton(text="🪪 Найти игрока", callback_data="act_search"),
                InlineKeyboardButton(text="⚔️ Дуэль 1х1", callback_data="act_duel"),
            ],
            [
                InlineKeyboardButton(text="🛡 Досье команды", callback_data="act_team"),
                InlineKeyboardButton(text="⭐ Избранное", callback_data="act_favs"),
            ],
        ]
    )
    text = (
        "⚽ <b>Привет! Это Futsal Scout Hub 5x5</b>\n\n"
        "Я собираю живую статистику сразу из <b>4 лиг Екатеринбурга</b> "
        "(<i>Лига 5х5</i>, <i>Лига Старт</i>, <i>ФФГЕ</i>, <i>Екабайт</i>), склеиваю профили игроков "
        "и рисую <b>PNG-карточки в стиле EA FC / FIFA FUT</b>.\n\n"
        "👇 <b>Как пользоваться — всё максимально просто:</b>\n"
        "• Просто напишите <b>фамилию игрока</b> в чат (например, <code>Решетов</code>) — получите готовую карточку!\n"
        "• Нажмите кнопки внизу экрана для <b>Дуэли 1х1</b>, <b>Разведки команды</b> или просмотра <b>Избранного</b>.\n"
        "• В любом групповом чате команды можно написать <code>@имя_бота Фамилия</code>!"
    )
    await message.answer(text, reply_markup=_build_main_reply_kb())
    await message.answer("⚡ <b>Быстрый старт:</b>", reply_markup=quick_kb)


@router.message(Command("help"))
@router.message(F.text == "❓ Помощь")
async def cmd_help(message: Message, state: FSMContext):
    await state.clear()
    text = (
        "📖 <b>Шпаргалка по Futsal Scout Bot</b>\n\n"
        "1️⃣ <b>Карточка игрока</b>\n"
        "Нажмите <code>🪪 Найти игрока</code> или просто напишите фамилию в чат. "
        "Под карточкой можно переключать амплуа (PIV/ALA/FIX/GK), фильтровать лиги и загружать фото!\n\n"
        "2️⃣ <b>Загрузка фото в общую базу</b>\n"
        "Откройте карточку игрока и нажмите <code>📸 Сменить фото</code> — "
        "фото сохранится в <code>futsal_scout.db</code> и сразу появится и в боте, и на сайте.\n\n"
        "3️⃣ <b>Дуэль 1х1 «В коробку!»</b>\n"
        "Команда <code>/vs Решетов - Иванов</code> или кнопка <code>⚔️ Дуэль 1х1</code>.\n\n"
        "4️⃣ <b>Досье на соперника</b>\n"
        "Команда <code>/team Солянка</code> или кнопка <code>🛡 Досье команды</code>.\n\n"
        "5️⃣ <b>Inline-режим для бесед</b>\n"
        "В любой группе Telegram начните сообщение с <code>@имя_бота Фамилия</code> — сможете отправить стату игрока прямо в чат!"
    )
    await message.answer(text, reply_markup=_build_main_reply_kb())


@router.message(Command("card"))
async def cmd_card(message: Message, state: FSMContext):
    await state.clear()
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or len(parts[1].strip()) < 2:
        await state.set_state(BotStates.waiting_player_search)
        await message.answer("🪪 Введите <b>фамилию и имя</b> игрока для создания карточки:", reply_markup=_build_cancel_kb())
        return
    await _search_and_send_player(message, parts[1])


@router.message(F.text == "🪪 Найти игрока")
async def btn_find_player(message: Message, state: FSMContext):
    await state.set_state(BotStates.waiting_player_search)
    await message.answer(
        "🔎 Введите <b>фамилию</b> (или фамилию и имя) игрока:\n<i>Например: Решетов</i>",
        reply_markup=_build_cancel_kb(),
    )


@router.message(F.text == "🎲 Игрок дня")
async def btn_random_player(message: Message, state: FSMContext):
    await state.clear()
    q = random.choice(RANDOM_QUERIES)
    wait_msg = await message.answer("🎲 Кручу скаут-рулетку по лигам Екатеринбурга...")
    try:
        players = await asyncio.to_thread(server.search_all_sources, q)
    except Exception:
        players = []
    if not players:
        await wait_msg.edit_text("😅 Лиги сейчас не ответили. Попробуйте ещё раз через пару секунд!")
        return
    p = random.choice(players[:8])
    pid = _register_session_player(p, pos=random.choice(["PIV", "ALA", "FIX"]), src="all")
    png_bytes, caption, kb = await asyncio.to_thread(_render_card_and_caption, pid)
    await wait_msg.delete()
    await message.answer_photo(
        photo=BufferedInputFile(png_bytes, filename=f"{pid}.png"),
        caption="🎲 <b>Игрок дня из рулетки!</b>\n\n" + caption,
        reply_markup=kb,
    )


@router.message(F.text == "⭐ Избранное")
@router.message(Command("favs"))
async def btn_favorites(message: Message, state: FSMContext):
    await state.clear()
    favs = await asyncio.to_thread(db.get_all_favorites)
    if not favs:
        await message.answer(
            "⭐ <b>Список избранного пока пуст.</b>\n\n"
            "Найдите любого игрока и нажмите под его карточкой <code>⭐ В избранное</code> — он появится здесь для быстрого доступа!",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="🪪 Найти игрока", callback_data="act_search")]]
            ),
        )
        return

    rows: List[List[InlineKeyboardButton]] = []
    for fav in favs[:15]:
        p_obj = _favorite_to_player_obj(fav)
        raw, _, _ = _extract_stats_for_source(p_obj, "all")
        st = cg.calculate_futsal_stats(**raw, pos=fav.get("position", "ALA"))
        btn_lbl = f"⭐ {fav['name']} · {_stat_label(st['ovr'])} {fav.get('position', 'ALA')}"
        rows.append([InlineKeyboardButton(text=btn_lbl[:58], callback_data=f"favopen:{fav['id']}")])

    await message.answer(
        f"⭐ <b>Избранные игроки ({len(favs)}):</b>\nНажмите на игрока, чтобы мгновенно сгенерировать его карточку:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@router.message(F.text == "🛡 Досье команды")
@router.message(Command("team"))
async def btn_team_scout(message: Message, state: FSMContext):
    parts = (message.text or "").split(maxsplit=1)
    if (message.text or "").startswith("/team") and len(parts) > 1:
        await state.clear()
        await _search_and_send_team(message, parts[1])
        return

    await state.set_state(BotStates.waiting_team_search)
    quick_rows = [
        [
            InlineKeyboardButton(text=f"🛡 {t}", callback_data=f"teamquick:{t}")
            for t in POPULAR_TEAMS[i : i + 2]
        ]
        for i in range(0, len(POPULAR_TEAMS), 2)
    ]
    quick_rows.append([InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_fsm")])
    await message.answer(
        "🛡 <b>Разведка соперника</b>\n\n"
        "Напишите название команды (например: <code>Солянка</code>) или выберите популярный клуб кнопкой:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=quick_rows),
    )


async def _search_and_send_team(target_msg: Message, query: str):
    q = query.strip()
    wait_msg = await target_msg.answer(f"🛡 Собираю досье на клуб <b>{html.escape(q)}</b> по всем 4 лигам...")
    try:
        teams = await asyncio.to_thread(server.search_all_teams, q)
    except Exception as e:
        await wait_msg.edit_text(f"❌ Ошибка при поиске команды: <code>{html.escape(str(e))}</code>")
        return

    if not teams:
        await wait_msg.edit_text(f"😕 Команда <b>«{html.escape(q)}»</b> не найдена. Попробуйте сократить название.")
        return

    lines = [f"🛡 <b>Досье по запросу «{html.escape(q)}»:</b>\n"]
    for t in teams[:6]:
        tname = html.escape(t.get("team_name") or t.get("name") or q)
        src = html.escape(t.get("source_name") or t.get("source_id") or "")
        div = html.escape(t.get("division") or t.get("tournament_name") or "")
        m = t.get("matches", 0)
        w = t.get("wins", 0)
        d = t.get("draws", 0)
        l = t.get("losses", 0)
        gf = t.get("goals_for", 0)
        ga = t.get("goals_against", 0)
        pts = t.get("points", 0)
        line = f"🏟 <b>{tname}</b>"
        if src:
            line += f" <i>({src})</i>"
        if div:
            line += f"\n└ 🏆 {div}"
        if m:
            line += f"\n└ 📊 И: <b>{m}</b> | В/Н/П: <b>{w}/{d}/{l}</b> | Мячи: <b>{gf}:{ga}</b> | Очки: <b>{pts}</b>"
        lines.append(line)

    await wait_msg.edit_text("\n\n".join(lines))


@router.message(F.text == "⚔️ Дуэль 1х1")
@router.message(Command("vs"))
async def btn_duel_start(message: Message, state: FSMContext):
    txt = (message.text or "").strip()
    if "-" in txt:
        parts = txt.split(maxsplit=1)
        if len(parts) > 1 and "-" in parts[1]:
            split_res = [x.strip() for x in parts[1].split("-", 1)]
            if len(split_res) == 2 and len(split_res[0]) >= 2 and len(split_res[1]) >= 2:
                p1_q, p2_q = split_res[0], split_res[1]
                await state.clear()
                wait_msg = await message.answer(f"⚔️ Готовлю арену: <b>{html.escape(p1_q)}</b> vs <b>{html.escape(p2_q)}</b>...")
                try:
                    res1, res2 = await asyncio.gather(
                        asyncio.to_thread(server.search_all_sources, p1_q),
                        asyncio.to_thread(server.search_all_sources, p2_q),
                    )
                except Exception as e:
                    logger.exception("Ошибка дуэли")
                    await wait_msg.edit_text(f"❌ Ошибка поиска игроков: <code>{html.escape(str(e))}</code>")
                    return
                if not res1 or not res2:
                    await wait_msg.edit_text("😕 Не удалось найти одного из игроков для дуэли. Попробуйте уточнить фамилии.")
                    return
                p1, p2 = res1[0], res2[0]
                pid1 = _register_session_player(p1, pos=p1.get("position", "ALA"))
                pid2 = _register_session_player(p2, pos=p2.get("position", "ALA"))
                duel_text = _simulate_duel_text(p1, p1.get("position", "ALA"), p2, p2.get("position", "ALA"))
                await wait_msg.edit_text(
                    duel_text,
                    reply_markup=InlineKeyboardMarkup(
                        inline_keyboard=[[InlineKeyboardButton(text="🔄 Реванш!", callback_data=f"rematch:{pid1}:{pid2}")]]
                    ),
                )
                return

    await state.set_state(BotStates.waiting_duel_p1)
    favs = await asyncio.to_thread(db.get_all_favorites)
    rows: List[List[InlineKeyboardButton]] = []
    for fav in favs[:4]:
        rows.append([InlineKeyboardButton(text=f"🔵 Выбрать: {fav['name']}", callback_data=f"duelpick1:{fav['id']}")])
    rows.append([InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_fsm")])
    await message.answer(
        "⚔️ <b>Дуэль 1х1 «В коробку!» — Шаг 1/2</b>\n\n"
        "Введите фамилию <b>первого игрока</b> (или выберите из избранного):",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


# =============================================================================
# ОБРАБОТКА ВВОДА В FSM СОСТОЯНИЯХ И ЗАГРУЗКИ ФОТО
# =============================================================================

@router.message(BotStates.waiting_avatar_upload, F.photo | F.document)
async def handle_avatar_photo(message: Message, state: FSMContext, bot: Bot):
    data = await state.get_data()
    pid = data.get("avatar_pid")
    if not pid or pid not in PLAYER_CACHE:
        await state.clear()
        await message.answer("⚠️ Сессия устарела. Найдите игрока заново и нажмите «Сменить фото».")
        return

    entry = PLAYER_CACHE[pid]
    player_obj = entry["player"]
    pname = player_obj.get("name") or player_obj.get("full_name") or ""

    if message.photo:
        file_target = message.photo[-1]
    elif message.document and (message.document.mime_type or "").startswith("image/"):
        file_target = message.document
    else:
        await message.answer(
            "📸 Пожалуйста, отправьте именно <b>фотографию</b> (JPG или PNG) или нажмите Отмена:",
            reply_markup=_build_cancel_kb(),
        )
        return

    buf = io.BytesIO()
    await bot.download(file_target, destination=buf)
    buf.seek(0)

    try:
        img = Image.open(buf).convert("RGB")
        img.thumbnail((450, 450), Image.Resampling.LANCZOS)
        out_buf = io.BytesIO()
        img.save(out_buf, format="JPEG", quality=88)
        b64 = base64.b64encode(out_buf.getvalue()).decode("ascii")
        data_uri = f"data:image/jpeg;base64,{b64}"
    except Exception as e:
        await message.answer(f"❌ Не удалось обработать изображение: {e}")
        return

    await asyncio.to_thread(db.save_avatar, pname, data_uri)
    player_obj["avatar"] = data_uri
    await state.clear()

    png_bytes, caption, kb = await asyncio.to_thread(_render_card_and_caption, pid)
    await message.answer_photo(
        photo=BufferedInputFile(png_bytes, filename=f"{pid}.png"),
        caption="✅ <b>Фото сохранено в общую базу сайта и бота!</b>\n\n" + caption,
        reply_markup=kb,
    )


@router.message(BotStates.waiting_avatar_upload)
async def handle_avatar_not_photo(message: Message):
    await message.answer(
        "📸 Пожалуйста, отправьте именно <b>фотографию</b> (картинкой, а не текстом) или нажмите Отмена:",
        reply_markup=_build_cancel_kb(),
    )


@router.message(BotStates.waiting_player_search, F.text)
async def fsm_player_search(message: Message, state: FSMContext):
    await state.clear()
    await _search_and_send_player(message, message.text or "")


@router.message(BotStates.waiting_team_search, F.text)
async def fsm_team_search(message: Message, state: FSMContext):
    await state.clear()
    await _search_and_send_team(message, message.text or "")


@router.message(BotStates.waiting_duel_p1, F.text)
async def fsm_duel_p1(message: Message, state: FSMContext):
    q = (message.text or "").strip()
    wait_msg = await message.answer(f"🔍 Ищу 1-го бойца: <b>{html.escape(q)}</b>...")
    try:
        res = await asyncio.to_thread(server.search_all_sources, q)
    except Exception as e:
        logger.exception("Ошибка поиска бойца 1")
        res = []
    if not res:
        await wait_msg.edit_text("😕 Игрок не найден. Введите другую фамилию:", reply_markup=_build_cancel_kb())
        return
    p1 = res[0]
    pid1 = _register_session_player(p1, pos=p1.get("position", "ALA"))
    await state.update_data(duel_pid1=pid1)
    await state.set_state(BotStates.waiting_duel_p2)

    favs = await asyncio.to_thread(db.get_all_favorites)
    rows: List[List[InlineKeyboardButton]] = []
    for fav in favs[:4]:
        rows.append([InlineKeyboardButton(text=f"🔴 Соперник: {fav['name']}", callback_data=f"duelpick2:{fav['id']}")])
    rows.append([InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_fsm")])

    await wait_msg.edit_text(
        f"✅ Боец 1: <b>{html.escape(p1.get('full_name') or p1['name'])}</b>\n\n"
        f"⚔️ <b>Шаг 2/2</b> — введите фамилию <b>второго игрока</b>:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@router.message(BotStates.waiting_duel_p2, F.text)
async def fsm_duel_p2(message: Message, state: FSMContext):
    data = await state.get_data()
    pid1 = data.get("duel_pid1")
    if not pid1 or pid1 not in PLAYER_CACHE:
        await state.clear()
        await message.answer("⚠️ Сессия дуэли сброшена. Нажмите ⚔️ Дуэль 1х1 ещё раз.")
        return

    q = (message.text or "").strip()
    wait_msg = await message.answer(f"🔍 Ищу 2-го бойца: <b>{html.escape(q)}</b>...")
    try:
        res = await asyncio.to_thread(server.search_all_sources, q)
    except Exception as e:
        logger.exception("Ошибка поиска бойца 1")
        res = []
    if not res:
        await wait_msg.edit_text("😕 Соперник не найден. Введите другую фамилию:", reply_markup=_build_cancel_kb())
        return

    p2 = res[0]
    pid2 = _register_session_player(p2, pos=p2.get("position", "ALA"))
    await state.clear()

    e1 = PLAYER_CACHE[pid1]
    duel_text = _simulate_duel_text(e1["player"], e1["pos"], p2, p2.get("position", "ALA"))
    await wait_msg.edit_text(
        duel_text,
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🔄 Реванш!", callback_data=f"rematch:{pid1}:{pid2}")]]
        ),
    )


# =============================================================================
# CALLBACK-ОБРАБОТЧИКИ INLINE КНОПОК
# =============================================================================

@router.callback_query(F.data == "cancel_fsm")
async def cb_cancel(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.message.edit_text("❌ Действие отменено.")
    await call.answer()


@router.callback_query(F.data == "act_search")
async def cb_act_search(call: CallbackQuery, state: FSMContext):
    await state.set_state(BotStates.waiting_player_search)
    await call.message.answer("🔎 Введите фамилию игрока:", reply_markup=_build_cancel_kb())
    await call.answer()


@router.callback_query(F.data == "act_duel")
async def cb_act_duel(call: CallbackQuery, state: FSMContext):
    await state.set_state(BotStates.waiting_duel_p1)
    await call.message.answer("⚔️ Введите фамилию <b>первого игрока</b> для дуэли 1х1:", reply_markup=_build_cancel_kb())
    await call.answer()


@router.callback_query(F.data == "act_team")
async def cb_act_team(call: CallbackQuery, state: FSMContext):
    await btn_team_scout(call.message, state)
    await call.answer()


@router.callback_query(F.data == "act_favs")
async def cb_act_favs(call: CallbackQuery, state: FSMContext):
    await btn_favorites(call.message, state)
    await call.answer()


@router.callback_query(F.data == "demo_reshetov")
async def cb_demo_reshetov(call: CallbackQuery):
    await call.answer("Генерирую пример карточки...")
    await _search_and_send_player(call.message, "Решетов Александр")


@router.callback_query(F.data.startswith("pick:"))
async def cb_pick_player(call: CallbackQuery):
    pid = call.data.split(":", 1)[1]
    if pid not in PLAYER_CACHE:
        await call.answer("⚠️ Список устарел, повторите поиск.", show_alert=True)
        return
    await call.answer("Рисую карточку...")
    png_bytes, caption, kb = await asyncio.to_thread(_render_card_and_caption, pid)
    await call.message.delete()
    await call.message.answer_photo(
        photo=BufferedInputFile(png_bytes, filename=f"{pid}.png"),
        caption=caption,
        reply_markup=kb,
    )


@router.callback_query(F.data.startswith("pos:"))
async def cb_change_pos(call: CallbackQuery):
    _, pid, new_pos = call.data.split(":", 2)
    if pid not in PLAYER_CACHE:
        await call.answer("⚠️ Карточка устарела, найдите игрока заново.", show_alert=True)
        return
    if PLAYER_CACHE[pid].get("pos") == new_pos:
        await call.answer(f"Амплуа {new_pos} уже выбрано")
        return
    PLAYER_CACHE[pid]["pos"] = new_pos
    await call.answer(f"Амплуа: {new_pos}")
    png_bytes, caption, kb = await asyncio.to_thread(_render_card_and_caption, pid)
    try:
        await call.message.edit_media(
            media=InputMediaPhoto(
                media=BufferedInputFile(png_bytes, filename=f"{pid}_{new_pos}.png"),
                caption=caption,
                parse_mode=ParseMode.HTML,
            ),
            reply_markup=kb,
        )
    except TelegramBadRequest:
        pass


@router.callback_query(F.data.startswith("src:"))
async def cb_change_src(call: CallbackQuery):
    _, pid, new_src = call.data.split(":", 2)
    if pid not in PLAYER_CACHE:
        await call.answer("⚠️ Карточка устарела, найдите игрока заново.", show_alert=True)
        return
    if PLAYER_CACHE[pid].get("src") == new_src:
        await call.answer("Эта лига уже выбрана")
        return
    PLAYER_CACHE[pid]["src"] = new_src
    await call.answer("Обновляю статистику...")
    png_bytes, caption, kb = await asyncio.to_thread(_render_card_and_caption, pid)
    try:
        await call.message.edit_media(
            media=InputMediaPhoto(
                media=BufferedInputFile(png_bytes, filename=f"{pid}_{new_src}.png"),
                caption=caption,
                parse_mode=ParseMode.HTML,
            ),
            reply_markup=kb,
        )
    except TelegramBadRequest:
        pass


@router.callback_query(F.data.startswith("det:"))
async def cb_details(call: CallbackQuery):
    pid = call.data.split(":", 1)[1]
    if pid not in PLAYER_CACHE:
        await call.answer("⚠️ Карточка устарела.", show_alert=True)
        return
    p = PLAYER_CACHE[pid]["player"]
    name = html.escape(p.get("full_name") or p.get("name") or "Игрок")

    lines = [f"📊 <b>Подробное досье и слияние: {name}</b>\n"]

    accounts = p.get("accounts") or []
    if len(accounts) > 1:
        lines.append(f"🔗 <b>Объединено аккаунтов ({len(accounts)}):</b>")
        for idx, a in enumerate(accounts, 1):
            src_lbl = a.get("source_name") or a.get("source_id") or "Лига"
            aid = f" · ID: <code>{a['account_id']}</code>" if a.get("account_id") else ""
            t_names = [t.get("team_name") for t in a.get("teams", []) if t.get("team_name")]
            t_str = f"\n   👕 <i>Команды:</i> {', '.join(t_names)}" if t_names else ""
            lines.append(
                f"{idx}. <b>{html.escape(src_lbl)}</b>{aid}:{t_str}\n"
                f"   📊 <b>{_stat_label(_matches(a, 'matches'))}</b>и, <b>{a.get('goals', 0)}</b>г + <b>{a.get('assists', 0)}</b>п, ЖК: {a.get('yellow_cards', 0)}"
            )
        lines.append("")
    elif accounts:
        a = accounts[0]
        src_lbl = a.get("source_name") or a.get("source_id") or "Лига"
        lines.append(f"👤 <b>Аккаунт:</b> {html.escape(src_lbl)} (ID: <code>{a.get('account_id', '—')}</code>)")

    sources_data = p.get("sources_data") or {}
    if sources_data:
        lines.append("\n🏆 <b>Суммарно по лигам:</b>")
        for sd in sources_data.values():
            if not isinstance(sd, dict):
                continue
            lines.append(
                f"• <b>{html.escape(sd.get('source_name', ''))}</b>: "
                f"<b>{_stat_label(_matches(sd, 'matches'))}</b>и, <b>{sd.get('goals', 0)}</b>г + <b>{sd.get('assists', 0)}</b>п, "
                f"ЖК: {sd.get('yellow_cards', 0)}"
            )

    teams = list((p.get("all_teams") or {}).values())
    if teams:
        lines.append("\n👕 <b>Выступления за команды:</b>")
        for t in sorted(teams, key=lambda x: x.get("matches", 0), reverse=True)[:10]:
            div_hint = f" <i>({html.escape(t['division'])})</i>" if t.get("division") else ""
            lines.append(
                f"• <b>{html.escape(t.get('team_name', ''))}</b>{div_hint}: "
                f"<b>{_stat_label(_matches(t, 'matches'))}</b>и, <b>{t.get('goals', 0)}</b>г, <b>{t.get('assists', 0)}</b>п"
            )

    lines.append(
        f"\nОбщая карьера: <b>{_stat_label(_matches(p, 'total_matches'))}</b> матчей, "
        f"<b>{p.get('total_goals', 0)}</b> голов, <b>{p.get('total_assists', 0)}</b> пасов."
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Привязать еще аккаунт", callback_data=f"linkacc:{pid}")],
        [InlineKeyboardButton(text="⭐ Сохранить слияние в БД", callback_data=f"fav:{pid}")],
        [InlineKeyboardButton(text="🔙 К карточке", callback_data=f"backcard:{pid}")],
    ])
    msg_body = "\n".join(lines)
    if len(msg_body) > 4000:
        msg_body = msg_body[:3990] + "\n…"
    await call.message.answer(msg_body, reply_markup=kb)
    await call.answer()


@router.callback_query(F.data.startswith("backcard:"))
async def cb_back_to_card(call: CallbackQuery):
    pid = call.data.split(":", 1)[1]
    if pid not in PLAYER_CACHE:
        await call.answer("⚠️ Карточка устарела.", show_alert=True)
        return
    png_bytes, caption, kb = await asyncio.to_thread(_render_card_and_caption, pid)
    await call.message.answer_photo(
        photo=BufferedInputFile(png_bytes, filename=f"{pid}.png"),
        caption=caption,
        reply_markup=kb,
    )
    await call.answer()


@router.callback_query(F.data.startswith("linkacc:"))
async def cb_link_account(call: CallbackQuery, state: FSMContext):
    pid = call.data.split(":", 1)[1]
    if pid not in PLAYER_CACHE:
        await call.answer("⚠️ Карточка устарела.", show_alert=True)
        return
    pname = PLAYER_CACHE[pid]["player"].get("full_name") or PLAYER_CACHE[pid]["player"].get("name")
    await state.set_state(BotStates.waiting_account_link)
    await state.update_data(link_pid=pid)
    await call.message.answer(
        f"🔗 <b>Слияние аккаунтов для игрока {html.escape(pname)}</b>\n\n"
        f"Отправьте ссылку на профиль игрока в любой из 4 лиг или его числовой ID:\n"
        f"• <b>Лига Старт:</b> <code>https://ligastart.ru/player/9789962</code> или <code>9789962</code>\n"
        f"• <b>Лига 5х5:</b> <code>https://liga5x5.ru/player/6005087</code> или <code>6005087</code>\n"
        f"• <b>ФФГЕ:</b> <code>https://ffge.nagradion.ru/tournament46310/player/772450</code>\n"
        f"• <b>Екабайт:</b> <code>https://екабайт.рф/player/1196878</code> или <code>1196878</code>\n\n"
        f"<i>Бот загрузит все команды, сезоны и статистику, объединит их с текущим профилем и сохранит в общую базу данных!</i>",
        reply_markup=_build_cancel_kb(),
    )
    await call.answer()


@router.message(BotStates.waiting_account_link)
async def state_account_link_received(message: Message, state: FSMContext):
    data = await state.get_data()
    pid = data.get("link_pid")
    if not pid or pid not in PLAYER_CACHE:
        await state.clear()
        await message.answer("⚠️ Карточка игрока устарела. Начните поиск заново.")
        return

    raw_input = (message.text or "").strip()
    wait_msg = await message.answer("🔄 Загружаю профиль и объединяю аккаунты...")

    try:
        acc = await asyncio.to_thread(server.fetch_player_account_by_url, raw_input)
    except Exception as e:
        logger.exception("Ошибка при загрузке аккаунта")
        acc = None

    if not acc:
        await wait_msg.edit_text(
            f"❌ Не удалось загрузить аккаунт по запросу: <code>{html.escape(raw_input)}</code>.\n"
            f"Убедитесь, что ссылка или ID корректны, либо попробуйте снова.",
            reply_markup=_build_cancel_kb(),
        )
        return

    entry = PLAYER_CACHE[pid]
    cur_p = entry["player"]

    extra_p = {
        "name": acc.get("name", cur_p.get("name")),
        "full_name": acc.get("name", cur_p.get("full_name")),
        "accounts": [acc],
        "all_teams": {t["team_name"]: t for t in acc.get("teams", []) if t.get("team_name")},
        "sources_data": {
            acc["source_id"]: {
                "source_id": acc["source_id"],
                "source_name": acc["source_name"],
                "matches": acc.get("matches", 0),
                "goals": acc.get("goals", 0),
                "assists": acc.get("assists", 0),
                "yellow_cards": acc.get("yellow_cards", 0),
                "red_cards": acc.get("red_cards", 0),
                "mvp_count": acc.get("mvp_count", 0),
                "player_url": acc.get("player_url", ""),
            }
        },
        "sources_found": [acc["source_name"]],
        "total_matches": acc.get("matches", 0),
        "total_goals": acc.get("goals", 0),
        "total_assists": acc.get("assists", 0),
        "total_yellow_cards": acc.get("yellow_cards", 0),
        "total_red_cards": acc.get("red_cards", 0),
        "total_mvp": acc.get("mvp_count", 0),
    }

    old_name = cur_p.get("full_name") or cur_p.get("name", "")
    new_name = acc.get("name", "")
    old_full = server.full_name_key(old_name)
    new_full = server.full_name_key(new_name)
    if (server.name_key(old_name) != server.name_key(new_name)
            or (old_full and new_full and old_full != new_full)):
        await wait_msg.edit_text("Имена в профилях различаются. Проверьте ссылку на игрока.",
                                 reply_markup=_build_cancel_kb())
        return
    merged_p = server.merge_player_profiles(cur_p, extra_p)
    cur_p.clear()
    cur_p.update(merged_p)

    raw, team_label, _ = _extract_stats_for_source(cur_p, "all")
    payload = {
        "name": cur_p.get("full_name") or cur_p.get("name"),
        "position": entry["pos"],
        "team": team_label,
        "avatar": cur_p.get("avatar") or "",
        "matches": raw["matches"],
        "team_matches": raw["matches"],
        "goals": raw["goals"],
        "assists": raw["assists"],
        "yellow_cards": raw["yc"],
        "red_cards": raw["rc"],
        "mvp_count": raw["mvp"],
        "sources_data": {
            "sources": cur_p.get("sources_data") or {},
            "teams": cur_p.get("all_teams") or {},
            "accounts": cur_p.get("accounts") or [],
        },
    }
    await asyncio.to_thread(db.save_favorite, payload)
    await state.clear()

    await wait_msg.delete()
    png_bytes, caption, kb = await asyncio.to_thread(_render_card_and_caption, pid)
    await message.answer(
        f"🔗 <b>Аккаунт успешно объединён!</b>\n"
        f"Добавлен аккаунт <b>#{acc['account_id']}</b> ({acc['source_name']}): "
        f"<b>{acc['matches']}</b>и, <b>{acc['goals']}</b>г, <b>{acc['assists']}</b>п.\n"
        f"Профиль обновлён и сохранён в базу данных!"
    )
    await message.answer_photo(
        photo=BufferedInputFile(png_bytes, filename=f"{pid}.png"),
        caption=caption,
        reply_markup=kb,
    )


@router.callback_query(F.data.startswith("ava:"))
async def cb_upload_avatar(call: CallbackQuery, state: FSMContext):
    pid = call.data.split(":", 1)[1]
    if pid not in PLAYER_CACHE:
        await call.answer("⚠️ Карточка устарела.", show_alert=True)
        return
    pname = PLAYER_CACHE[pid]["player"].get("full_name") or PLAYER_CACHE[pid]["player"].get("name")
    await state.set_state(BotStates.waiting_avatar_upload)
    await state.update_data(avatar_pid=pid)
    await call.message.answer(
        f"📸 Отправьте новое фото для игрока <b>{html.escape(pname)}</b> прямо сюда в чат.\n"
        f"<i>Оно автоматически сохранится и появится на веб-сайте и в боте!</i>",
        reply_markup=_build_cancel_kb(),
    )
    await call.answer()


@router.callback_query(F.data.startswith("fav:"))
async def cb_save_fav(call: CallbackQuery):
    pid = call.data.split(":", 1)[1]
    if pid not in PLAYER_CACHE:
        await call.answer("⚠️ Карточка устарела.", show_alert=True)
        return
    entry = PLAYER_CACHE[pid]
    p = entry["player"]
    raw, team_label, _ = _extract_stats_for_source(p, "all")
    payload = {
        "name": p.get("full_name") or p.get("name"),
        "position": entry["pos"],
        "team": team_label,
        "avatar": p.get("avatar") or "",
        "matches": raw["matches"],
        "team_matches": raw["matches"],
        "goals": raw["goals"],
        "assists": raw["assists"],
        "yellow_cards": raw["yc"],
        "red_cards": raw["rc"],
        "mvp_count": raw["mvp"],
        "sources_data": {
            "sources": p.get("sources_data") or {},
            "teams": p.get("all_teams") or {},
            "accounts": p.get("accounts") or [],
        },
    }
    await asyncio.to_thread(db.save_favorite, payload)
    await call.answer("⭐ Игрок сохранён в Избранное (общая БД с сайтом)!", show_alert=True)


@router.callback_query(F.data.startswith("favopen:"))
async def cb_open_fav(call: CallbackQuery):
    fav_id = int(call.data.split(":", 1)[1])
    favs = await asyncio.to_thread(db.get_all_favorites)
    target = next((f for f in favs if f["id"] == fav_id), None)
    if not target:
        await call.answer("Игрок не найден в избранном.", show_alert=True)
        return
    await call.answer("Открываю карточку...")
    p_obj = _favorite_to_player_obj(target)
    pid = _register_session_player(p_obj, pos=target.get("position", "ALA"), src="all")
    png_bytes, caption, kb = await asyncio.to_thread(_render_card_and_caption, pid)
    await call.message.answer_photo(
        photo=BufferedInputFile(png_bytes, filename=f"{pid}.png"),
        caption=caption,
        reply_markup=kb,
    )


@router.callback_query(F.data.startswith("duel1:"))
async def cb_duel_from_card(call: CallbackQuery, state: FSMContext):
    pid1 = call.data.split(":", 1)[1]
    if pid1 not in PLAYER_CACHE:
        await call.answer("⚠️ Карточка устарела.", show_alert=True)
        return
    p1 = PLAYER_CACHE[pid1]["player"]
    await state.update_data(duel_pid1=pid1)
    await state.set_state(BotStates.waiting_duel_p2)

    favs = await asyncio.to_thread(db.get_all_favorites)
    rows: List[List[InlineKeyboardButton]] = []
    for fav in favs[:4]:
        rows.append([InlineKeyboardButton(text=f"🔴 Соперник: {fav['name']}", callback_data=f"duelpick2:{fav['id']}")])
    rows.append([InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_fsm")])

    await call.message.answer(
        f"⚔️ Боец 1: <b>{html.escape(p1.get('full_name') or p1['name'])}</b>\n"
        f"Введите фамилию <b>второго игрока</b> (или выберите кнопкой):",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    await call.answer()


@router.callback_query(F.data.startswith("duelpick1:"))
async def cb_duel_pick1(call: CallbackQuery, state: FSMContext):
    fav_id = int(call.data.split(":", 1)[1])
    favs = await asyncio.to_thread(db.get_all_favorites)
    target = next((f for f in favs if f["id"] == fav_id), None)
    if not target:
        await call.answer("Не найдено", show_alert=True)
        return
    p1 = _favorite_to_player_obj(target)
    pid1 = _register_session_player(p1, pos=target.get("position", "ALA"))
    await state.update_data(duel_pid1=pid1)
    await state.set_state(BotStates.waiting_duel_p2)

    rows = [
        [InlineKeyboardButton(text=f"🔴 Соперник: {f['name']}", callback_data=f"duelpick2:{f['id']}")]
        for f in favs[:4] if f["id"] != fav_id
    ]
    rows.append([InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_fsm")])
    await call.message.edit_text(
        f"✅ Боец 1: <b>{html.escape(target['name'])}</b>\n\n⚔️ <b>Шаг 2/2</b> — введите фамилию <b>второго игрока</b>:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    await call.answer()


@router.callback_query(F.data.startswith("duelpick2:"))
async def cb_duel_pick2(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    pid1 = data.get("duel_pid1")
    if not pid1 or pid1 not in PLAYER_CACHE:
        await state.clear()
        await call.answer("Сессия истекла", show_alert=True)
        return
    fav_id = int(call.data.split(":", 1)[1])
    favs = await asyncio.to_thread(db.get_all_favorites)
    target = next((f for f in favs if f["id"] == fav_id), None)
    if not target:
        await call.answer("Не найдено", show_alert=True)
        return
    p2 = _favorite_to_player_obj(target)
    pid2 = _register_session_player(p2, pos=target.get("position", "ALA"))
    await state.clear()

    e1 = PLAYER_CACHE[pid1]
    duel_text = _simulate_duel_text(e1["player"], e1["pos"], p2, target.get("position", "ALA"))
    await call.message.edit_text(
        duel_text,
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🔄 Реванш!", callback_data=f"rematch:{pid1}:{pid2}")]]
        ),
    )
    await call.answer()


@router.callback_query(F.data.startswith("rematch:"))
async def cb_rematch(call: CallbackQuery):
    _, pid1, pid2 = call.data.split(":", 2)
    if pid1 not in PLAYER_CACHE or pid2 not in PLAYER_CACHE:
        await call.answer("⚠️ Дуэль устарела, запустите новую.", show_alert=True)
        return
    e1, e2 = PLAYER_CACHE[pid1], PLAYER_CACHE[pid2]
    duel_text = _simulate_duel_text(e1["player"], e1["pos"], e2["player"], e2["pos"])
    try:
        await call.message.edit_text(
            duel_text,
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="🔄 Ещё реванш!", callback_data=f"rematch:{pid1}:{pid2}")]]
            ),
        )
    except TelegramBadRequest:
        pass
    await call.answer("Реванш сыгран!")


@router.callback_query(F.data.startswith("teamquick:"))
async def cb_team_quick(call: CallbackQuery, state: FSMContext):
    await state.clear()
    team_name = call.data.split(":", 1)[1]
    await call.answer(f"Ищу {team_name}...")
    await _search_and_send_team(call.message, team_name)


# =============================================================================
# INLINE-РЕЖИМ (@botname Фамилия в любом групповом чате)
# =============================================================================

@router.inline_query()
async def inline_player_search(inline_query: InlineQuery):
    q = (inline_query.query or "").strip()
    if len(q) < 2:
        return
    try:
        players = await asyncio.to_thread(server.search_all_sources, q)
    except Exception:
        players = []

    results = []
    for idx, p in enumerate(players[:8]):
        raw, team_label, league_label = _extract_stats_for_source(p, "all")
        st = cg.calculate_futsal_stats(**raw, pos="ALA")
        pname = p.get("full_name") or p.get("name") or "Игрок"
        msg_text = (
            f"🪪 <b>{html.escape(pname)}</b> — <b>{_stat_label(st['ovr'])} ALA</b>\n"
            f"👕 Клуб: <b>{html.escape(team_label)}</b>\n"
            f"🏆 Лиги: <i>{html.escape(league_label)}</i>\n\n"
            f"⚽ Матчи: <b>{_stat_label(st['matches'])}</b> · 🥅 Голы: <b>{st['goals']}</b> · 🎯 Пасы: <b>{st['assists']}</b>\n"
            f"⚡ FIN <b>{_stat_label(st['fin'])}</b> | VIS <b>{_stat_label(st['vis'])}</b> | IMP <b>{_stat_label(st['imp'])}</b> | "
            f"DISC <b>{_stat_label(st['disc'])}</b> | EXP <b>{_stat_label(st['exp'])}</b> | THR <b>{_stat_label(st['thr'])}</b>"
        )
        results.append(
            InlineQueryResultArticle(
                id=f"inl_{idx}",
                title=f"{pname} — {_stat_label(st['ovr'])} OVR",
                description=f"{team_label} | {_stat_label(st['matches'])}и, {st['goals']}г + {st['assists']}п",
                input_message_content=InputTextMessageContent(message_text=msg_text, parse_mode=ParseMode.HTML),
            )
        )

    await inline_query.answer(results, cache_time=60)


# =============================================================================
# СВОБОДНЫЙ ТЕКСТ (ЕСЛИ ПОЛЬЗОВАТЕЛЬ ПРОСТО НАПИСАЛ ФАМИЛИЮ В ЛИЧКЕ)
# =============================================================================

@router.message(F.chat.type == "private", F.text)
async def fallback_text_search(message: Message):
    txt = (message.text or "").strip()
    if txt.startswith("/"):
        await message.answer("🤔 Неизвестная команда. Нажмите <code>❓ Помощь</code> или выберите кнопку меню внизу.")
        return
    await _search_and_send_player(message, txt)


# =============================================================================
# ТОЧКА ВХОДА
# =============================================================================

class ReliableAiohttpSession(AiohttpSession):
    """Сессия с принудительным IPv4 и поддержкой системных прокси/VPN."""

    def __init__(self, **kwargs):
        # Подхватываем системный HTTP/HTTPS прокси из Windows, если задан
        if "proxy" not in kwargs:
            sys_proxies = urllib.request.getproxies()
            proxy_url = sys_proxies.get("https") or sys_proxies.get("http")
            if proxy_url:
                kwargs["proxy"] = proxy_url
        super().__init__(**kwargs)
        self._connector_init["family"] = socket.AF_INET

    async def create_session(self) -> aiohttp.ClientSession:
        if self._should_reset_connector:
            await self.close()

        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                connector=self._connector_type(**self._connector_init),
                headers={"User-Agent": "FutsalScoutBot/1.0 aiogram/3"},
                trust_env=True,
            )
            self._should_reset_connector = False

        return self._session


async def main():
    token = (os.getenv("BOT_TOKEN") or "").strip()
    if not token or "ВСТАВЬТЕ_СЮДА" in token:
        print("=" * 65)
        print(" [!] НЕ ЗАДАН ТОКЕН TELEGRAM-БОТА!")
        print(" 1. Откройте @BotFather в Telegram и создайте бота (/newbot)")
        print(" 2. Создайте файл .env рядом с bot.py (или скопируйте .env.example)")
        print(" 3. Впишите строку: BOT_TOKEN=ваш_токен_от_botfather")
        print("=" * 65)
        sys.exit(1)

    print(">>> Подключаюсь к Telegram API...", flush=True)
    bot = Bot(
        token=token,
        session=ReliableAiohttpSession(timeout=20),
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    try:
        me = None
        while me is None:
            try:
                me = await bot.get_me()
            except Exception as e:
                print(
                    f"[!] Нет ответа от api.telegram.org ({type(e).__name__}). "
                    f"Проверьте интернет/VPN — повтор через 3 сек...",
                    flush=True,
                )
                await asyncio.sleep(3)

        try:
            await bot.set_my_commands([
                BotCommand(command="start", description="Главное меню и быстрый старт"),
                BotCommand(command="card", description="Найти игрока и сделать карточку"),
                BotCommand(command="vs", description="Дуэль 1х1 (Игрок1 - Игрок2)"),
                BotCommand(command="team", description="Досье на команду"),
                BotCommand(command="favs", description="Избранные игроки"),
                BotCommand(command="help", description="Шпаргалка по функциям"),
            ])
        except Exception as e:
            logger.warning(f"Не удалось обновить меню команд: {e}")

        logger.info(f"Бот @{me.username} запущен и готов к работе!")
        print(f">>> Telegram-бот @{me.username} успешно запущен! Ожидаю сообщения...", flush=True)
        while True:
            try:
                await dp.start_polling(bot, polling_timeout=20)
                break
            except (asyncio.CancelledError, KeyboardInterrupt):
                logger.info("Бот остановлен пользователем.")
                break
            except Exception as e:
                logger.warning(f"Ошибка polling ({e}), переподключаюсь через 3 сек...")
                await asyncio.sleep(3)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
    else:
        asyncio.run(main())
