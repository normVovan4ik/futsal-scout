# -*- coding: utf-8 -*-
"""
Генератор характеристик v3 и студийных PNG-карточек для Futsal Scout Bot.
Использует Pillow (PIL) для рендера карточек в стиле EA FC / FIFA FUT 5x5.
"""

import base64
import io
import math
import os
import re
from typing import Dict, List, Optional, Tuple

import requests
from PIL import Image, ImageDraw, ImageFilter, ImageFont

# Пути к системным шрифтам Windows (с поддержкой кириллицы) + fallback
FONT_BOLD_CANDIDATES = [
    r"C:\Windows\Fonts\segoeuib.ttf",
    r"C:\Windows\Fonts\arialbd.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]
FONT_REG_CANDIDATES = [
    r"C:\Windows\Fonts\segoeui.ttf",
    r"C:\Windows\Fonts\arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]

ROLE_TITLES = {
    "PIV": "СТОЛП (НАКОНЕЧНИК)",
    "ALA": "БРОВКА / УНИВЕРСАЛ",
    "FIX": "ЗАЩИТНИК (СТОЛБ)",
    "GK": "ВРАТАРЬ",
}


def _load_font(size: int, bold: bool = True) -> ImageFont.FreeTypeFont:
    candidates = FONT_BOLD_CANDIDATES if bold else FONT_REG_CANDIDATES
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    return ImageFont.load_default()


def calculate_futsal_stats(
    matches: Optional[int],
    goals: int,
    assists: Optional[int],
    yc: int = 0,
    rc: int = 0,
    mvp: int = 0,
    pos: str = "ALA",
    flag_backpost: bool = False,
    flag_fifth: bool = False,
) -> Dict[str, Optional[int]]:
    """
    Рассчитывает характеристики FUT 5x5 по сбалансированным формулам v3
    (синхронизировано с app.js).
    """
    clamp = lambda v, lo=35, hi=99: min(hi, max(lo, int(v)))

    played = max(0, int(matches or 0))
    can_rate = played > 0 and assists is not None
    m = max(1, played)
    g = max(0, int(goals or 0))
    a = max(0, int(assists or 0))
    y = max(0, int(yc or 0))
    r = max(0, int(rc or 0))
    mv = max(0, int(mvp or 0))
    pos = (pos or "ALA").upper()

    g_per_m = g / m
    a_per_m = a / m
    pts_per_m = (g + a) / m
    foul_rate = (y * 8 + r * 18) / m

    fin = clamp(round(50 + math.pow(g_per_m, 0.78) * 52) + (2 if flag_backpost else 0))
    vis = clamp(round(50 + math.pow(a_per_m, 0.78) * 52))
    mvp_bonus = min(3, round(mv * 0.6))
    imp = clamp(round(50 + math.pow(pts_per_m, 0.82) * 31) + mvp_bonus)
    disc = clamp(round(96 - foul_rate * 7.5))
    exp = clamp(round(46 + math.pow(m, 0.47) * 4.4))
    thr = clamp(round(48 + g_per_m * 30 + a_per_m * 24 + min(g_per_m, a_per_m) * 24))

    if pos == "PIV":
        ovr = round(fin * 0.35 + imp * 0.25 + thr * 0.20 + vis * 0.10 + exp * 0.10)
    elif pos == "FIX":
        ovr = round(disc * 0.30 + exp * 0.22 + imp * 0.20 + thr * 0.15 + vis * 0.13)
    elif pos == "GK":
        ovr = round(disc * 0.35 + exp * 0.25 + thr * 0.15 + (round(vis * 0.15 + 15) if flag_fifth else 25))
    else:  # ALA
        ovr = round(vis * 0.28 + imp * 0.25 + thr * 0.22 + fin * 0.15 + exp * 0.10)

    ovr = clamp(ovr)

    return {
        "fin": fin if can_rate else None,
        "vis": vis if can_rate else None,
        "imp": imp if can_rate else None,
        "disc": disc if can_rate else None,
        "exp": exp if can_rate else None,
        "thr": thr if can_rate else None,
        "ovr": ovr if can_rate else None,
        "matches": played if matches is not None else None,
        "goals": g,
        "assists": a if assists is not None else None,
        "yc": y,
        "rc": r,
        "mvp": mv,
    }


def detect_player_badges(stats: Dict[str, Optional[int]], pos: str = "ALA") -> List[Tuple[str, Tuple[int, int, int]]]:
    """Определяет перки/бейджи игрока по его статистике."""
    if stats["ovr"] is None:
        return []
    badges: List[Tuple[str, Tuple[int, int, int]]] = []
    if stats["exp"] >= 85:
        badges.append(("БУДИЛЬНИК В 9:00", (245, 158, 11)))
    if stats["goals"] >= 10 and (stats["goals"] / max(1, stats["matches"])) >= 0.4:
        badges.append(("ДАЛЬНЯЯ ШТАНГА", (244, 63, 94)))
    if stats["assists"] > stats["goals"] and stats["assists"] >= 6:
        badges.append(("АЛЬТРУИСТ", (168, 85, 247)))
    if stats["yc"] >= 3 or stats["rc"] > 0:
        badges.append(("КОСТОЛОМ", (234, 179, 8)))
    if stats["mvp"] >= 3:
        badges.append((f"MVP x{stats['mvp']}", (16, 185, 129)))
    if pos == "GK":
        badges.append(("СТЕНА В РАМЕ", (56, 189, 248)))
    return badges[:4]


def _decode_avatar(avatar_str: Optional[str]) -> Optional[Image.Image]:
    """Декодирует аватар из base64 data URI или скачивает по URL."""
    if not avatar_str or avatar_str.startswith("data:image/svg"):
        return None
    try:
        if avatar_str.startswith("data:image"):
            header, b64 = avatar_str.split(",", 1)
            raw = base64.b64decode(b64)
            return Image.open(io.BytesIO(raw)).convert("RGBA")
        if avatar_str.startswith("http://") or avatar_str.startswith("https://"):
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124",
                "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
                "Accept-Language": "ru-RU,ru;q=0.9",
            }
            resp = requests.get(avatar_str, headers=headers, timeout=4)
            if resp.status_code == 200 and resp.content:
                return Image.open(io.BytesIO(resp.content)).convert("RGBA")
    except Exception:
        return None
    return None


def _fit_cover(img: Image.Image, target_w: int, target_h: int) -> Image.Image:
    """Обрезает изображение по принципу CSS object-fit: cover с акцентом на лицо."""
    src_w, src_h = img.size
    if src_w == 0 or src_h == 0:
        return img.resize((target_w, target_h), Image.Resampling.LANCZOS)
    ratio = max(target_w / src_w, target_h / src_h)
    new_w = int(src_w * ratio)
    new_h = int(src_h * ratio)
    resized = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
    left = max(0, (new_w - target_w) // 2)
    top = max(0, int((new_h - target_h) * 0.15))
    return resized.crop((left, top, left + target_w, top + target_h))


def _draw_linear_gradient(size: Tuple[int, int], c1: Tuple[int, int, int], c2: Tuple[int, int, int]) -> Image.Image:
    w, h = size
    base = Image.new("RGBA", (w, h))
    draw = ImageDraw.Draw(base)
    for y in range(h):
        t = y / max(1, h - 1)
        r = int(c1[0] * (1 - t) + c2[0] * t)
        g = int(c1[1] * (1 - t) + c2[1] * t)
        b = int(c1[2] * (1 - t) + c2[2] * t)
        draw.line([(0, y), (w, y)], fill=(r, g, b, 255))
    return base


def _rounded_mask(size: Tuple[int, int], radius: int) -> Image.Image:
    mask = Image.new("L", size, 0)
    d = ImageDraw.Draw(mask)
    d.rounded_rectangle([(0, 0), (size[0] - 1, size[1] - 1)], radius=radius, fill=255)
    return mask


def _draw_text_shadow(
    draw: ImageDraw.ImageDraw,
    xy: Tuple[float, float],
    text: str,
    font: ImageFont.FreeTypeFont,
    fill: Tuple[int, int, int, int],
    anchor: str = "la",
    shadow_offset: int = 3,
):
    x, y = xy
    draw.text((x + shadow_offset, y + shadow_offset), text, font=font, fill=(0, 0, 0, 210), anchor=anchor)
    draw.text((x, y), text, font=font, fill=fill, anchor=anchor)


def _draw_ru_flag(draw: ImageDraw.ImageDraw, x: int, y: int, w: int = 44, h: int = 28):
    """Рисует аккуратный флаг России без зависимости от emoji-шрифтов."""
    stripe_h = h // 3
    draw.rounded_rectangle([(x - 2, y - 2), (x + w + 2, y + h + 2)], radius=5, fill=(212, 175, 55, 160))
    draw.rectangle([(x, y), (x + w, y + stripe_h)], fill=(255, 255, 255, 255))
    draw.rectangle([(x, y + stripe_h), (x + w, y + stripe_h * 2)], fill=(0, 57, 166, 255))
    draw.rectangle([(x, y + stripe_h * 2), (x + w, y + h)], fill=(213, 43, 30, 255))


def render_player_card_png(
    name: str,
    team: str,
    pos: str,
    stats: Dict[str, Optional[int]],
    avatar_str: Optional[str] = None,
    league_label: str = "Все лиги",
) -> bytes:
    """
    Генерирует PNG-карточку игрока 700x1040 и возвращает её в виде байтов.
    """
    W, H = 700, 1040
    PAD = 26
    CARD_W, CARD_H = W - PAD * 2, H - PAD * 2
    RADIUS = 42

    ovr = stats["ovr"] or 0
    pos = (pos or "ALA").upper()
    role_title = ROLE_TITLES.get(pos, "УНИВЕРСАЛ")

    # Цветовая палитра в зависимости от уровня OVR
    if ovr >= 85:
        bg_top, bg_bot = (36, 30, 22), (10, 9, 8)
        accent = (251, 212, 93)
        border_col = (212, 175, 55)
        glow_col = (245, 158, 11, 130)
        tier_tag = "ELITE GOLD"
    elif ovr >= 75:
        bg_top, bg_bot = (32, 28, 20), (13, 12, 10)
        accent = (245, 198, 72)
        border_col = (196, 154, 42)
        glow_col = (212, 175, 55, 95)
        tier_tag = "GOLD RARE"
    elif ovr >= 65:
        bg_top, bg_bot = (30, 36, 46), (13, 16, 22)
        accent = (203, 213, 225)
        border_col = (148, 163, 184)
        glow_col = (148, 163, 184, 95)
        tier_tag = "SILVER"
    else:
        bg_top, bg_bot = (42, 28, 22), (16, 11, 9)
        accent = (217, 149, 102)
        border_col = (168, 107, 62)
        glow_col = (180, 110, 60, 85)
        tier_tag = "BRONZE"

    # Холст с прозрачными углами и внешним свечением
    canvas = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    glow_layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow_layer)
    gd.rounded_rectangle([(PAD, PAD), (W - PAD, H - PAD)], radius=RADIUS, fill=glow_col)
    glow_layer = glow_layer.filter(ImageFilter.GaussianBlur(16))
    canvas.alpha_composite(glow_layer)

    # Основа карточки
    card_bg = _draw_linear_gradient((CARD_W, CARD_H), bg_top, bg_bot)
    bg_draw = ImageDraw.Draw(card_bg)

    # Тонкая диагональная текстура
    for i in range(-CARD_H, CARD_W + CARD_H, 46):
        bg_draw.line([(i, 0), (i + 300, CARD_H)], fill=(accent[0], accent[1], accent[2], 12), width=2)

    # Мягкий верхний отблеск
    sheen = Image.new("RGBA", (CARD_W, CARD_H), (0, 0, 0, 0))
    sd = ImageDraw.Draw(sheen)
    sd.ellipse([(-80, -180), (CARD_W + 80, 320)], fill=(accent[0], accent[1], accent[2], 24))
    sheen = sheen.filter(ImageFilter.GaussianBlur(35))
    card_bg.alpha_composite(sheen)

    # Применяем маску скругления карточки
    card_mask = _rounded_mask((CARD_W, CARD_H), RADIUS)
    card_layer = Image.new("RGBA", (CARD_W, CARD_H), (0, 0, 0, 0))
    card_layer.paste(card_bg, (0, 0), card_mask)

    draw = ImageDraw.Draw(card_layer)

    # Фото игрока справа сверху
    photo_x, photo_y, photo_w, photo_h = 305, 36, 305, 360
    photo_box = Image.new("RGBA", (photo_w, photo_h), (15, 23, 42, 255))
    avatar_img = _decode_avatar(avatar_str)
    if avatar_img:
        fitted = _fit_cover(avatar_img, photo_w, photo_h)
        photo_box.paste(fitted, (0, 0), fitted)
    else:
        # Стильный силуэт
        pd = ImageDraw.Draw(photo_box)
        pd.ellipse([(photo_w // 2 - 52, 56), (photo_w // 2 + 52, 160)], fill=(accent[0], accent[1], accent[2], 170))
        pd.pieslice([(photo_w // 2 - 115, 175), (photo_w // 2 + 115, 420)], 180, 360, fill=(accent[0], accent[1], accent[2], 170))

    # Нижнее затухание портрета
    fade = Image.new("RGBA", (photo_w, photo_h), (0, 0, 0, 0))
    fd = ImageDraw.Draw(fade)
    fade_start = int(photo_h * 0.55)
    for y in range(fade_start, photo_h):
        alpha = int(245 * ((y - fade_start) / max(1, photo_h - fade_start)) ** 1.3)
        fd.line([(0, y), (photo_w, y)], fill=(bg_bot[0], bg_bot[1], bg_bot[2], alpha))
    photo_box.alpha_composite(fade)

    photo_mask = _rounded_mask((photo_w, photo_h), 28)
    card_layer.paste(photo_box, (photo_x, photo_y), photo_mask)
    draw.rounded_rectangle([(photo_x, photo_y), (photo_x + photo_w, photo_y + photo_h)], radius=28, outline=(*border_col, 130), width=2)

    # Левый верхний блок: OVR, позиция, флаг, команда
    f_ovr = _load_font(88, bold=True)
    f_pos = _load_font(34, bold=True)
    f_role = _load_font(14, bold=True)
    f_short_team = _load_font(18, bold=True)
    f_tier = _load_font(12, bold=True)

    _draw_text_shadow(draw, (42, 34), str(ovr) if ovr else "—", f_ovr, (*accent, 255), shadow_offset=4)
    _draw_text_shadow(draw, (44, 128), pos, f_pos, (*accent, 255), shadow_offset=2)
    draw.text((44, 172), role_title, font=f_role, fill=(253, 230, 138, 210))

    _draw_ru_flag(draw, 44, 210, w=46, h=30)

    short_team = (team or "5х5").split("(")[0].strip().split()[0][:14].upper()
    draw.text((44, 254), short_team, font=f_short_team, fill=(226, 232, 240, 235))
    draw.text((44, 284), f"• {tier_tag}", font=f_tier, fill=(*accent, 175))
    draw.text((44, 304), f"• {league_label.upper()[:20]}", font=f_tier, fill=(148, 163, 184, 220))

    # Разделительная линия сверху имени
    div1_y = 420
    draw.line([(40, div1_y), (CARD_W - 40, div1_y)], fill=(*border_col, 130), width=2)
    cx = CARD_W // 2
    draw.polygon([(cx, div1_y - 5), (cx + 6, div1_y), (cx, div1_y + 5), (cx - 6, div1_y)], fill=(*accent, 255))

    # Имя игрока (с автоподбором шрифта под длинные ФИО)
    clean_name = (name or "ИГРОК").strip().upper()
    name_size = 38
    if len(clean_name) > 22:
        name_size = 25
    elif len(clean_name) > 17:
        name_size = 30
    elif len(clean_name) > 13:
        name_size = 34
    f_name = _load_font(name_size, bold=True)
    _draw_text_shadow(draw, (cx, 456), clean_name, f_name, (255, 245, 210, 255), anchor="mm", shadow_offset=3)

    # Команда
    clean_team = (team or "КОМАНДА 5х5").strip().upper()
    if len(clean_team) > 36:
        clean_team = clean_team[:34] + "…"
    f_team = _load_font(16, bold=True)
    draw.text((cx, 492), clean_team, font=f_team, fill=(253, 230, 138, 210), anchor="mm")

    div2_y = 518
    draw.line([(40, div2_y), (CARD_W - 40, div2_y)], fill=(*border_col, 130), width=2)

    # Блок 6 характеристик (2 колонки × 3 строки)
    sx, sy, sw, sh = 38, 538, CARD_W - 76, 250
    draw.rounded_rectangle([(sx, sy), (sx + sw, sy + sh)], radius=24, fill=(6, 10, 20, 205), outline=(*border_col, 90), width=2)
    draw.line([(sx + sw // 2, sy + 16), (sx + sw // 2, sy + sh - 16)], fill=(*border_col, 55), width=2)
    draw.line([(sx + 20, sy + 83), (sx + sw - 20, sy + 83)], fill=(*border_col, 40), width=1)
    draw.line([(sx + 20, sy + 166), (sx + sw - 20, sy + 166)], fill=(*border_col, 40), width=1)

    f_stat_num = _load_font(34, bold=True)
    f_stat_lbl = _load_font(18, bold=True)
    f_stat_sub = _load_font(13, bold=False)

    rows = [
        ((stats["fin"], "FIN", "Голы"), (stats["vis"], "VIS", "Плеймейкер")),
        ((stats["imp"], "IMP", "Влияние"), (stats["disc"], "DISC", "Дисциплина")),
        ((stats["exp"], "EXP", "Опыт"), (stats["thr"], "THR", "Угроза")),
    ]
    for r_idx, (left_item, right_item) in enumerate(rows):
        row_cy = sy + 42 + r_idx * 83
        for col_idx, (val, lbl, sub) in enumerate([left_item, right_item]):
            x_left = sx + 26 if col_idx == 0 else sx + sw // 2 + 26
            x_right = sx + sw // 2 - 24 if col_idx == 0 else sx + sw - 24
            _draw_text_shadow(draw, (x_left, row_cy), str(val) if val is not None else "—", f_stat_num, (*accent, 255), anchor="lm", shadow_offset=2)
            draw.text((x_right, row_cy - 10), lbl, font=f_stat_lbl, fill=(254, 240, 138, 245), anchor="rm")
            draw.text((x_right, row_cy + 13), f"({sub})", font=f_stat_sub, fill=(148, 163, 184, 225), anchor="rm")

    # Строка реальной статистики (Матчи / Голы / Пасы)
    f_meta = _load_font(15, bold=True)
    matches_label = stats["matches"] if stats["matches"] is not None else "—"
    assists_label = stats["assists"] if stats["assists"] is not None else "—"
    meta_text = f"МАТЧИ: {matches_label}   |   ГОЛЫ: {stats['goals']}   |   ПАСЫ: {assists_label}   |   ЖК/КК: {stats['yc']}/{stats['rc']}"
    draw.text((cx, 816), meta_text, font=f_meta, fill=(203, 213, 225, 225), anchor="mm")

    # Бейджи достижений
    badges = detect_player_badges(stats, pos)
    if badges:
        f_badge = _load_font(13, bold=True)
        badge_items = []
        for title, col in badges:
            bbox = draw.textbbox((0, 0), title, font=f_badge)
            bw = (bbox[2] - bbox[0]) + 26
            badge_items.append((title, col, bw))

        # Распределяем в 1 или 2 строки по центру
        lines: List[List[Tuple[str, Tuple[int, int, int], int]]] = [[]]
        cur_w = 0
        max_line_w = CARD_W - 60
        for item in badge_items:
            if cur_w + item[2] + 10 > max_line_w and lines[-1]:
                lines.append([])
                cur_w = 0
            lines[-1].append(item)
            cur_w += item[2] + 10

        start_y = 856 if len(lines) == 1 else 846
        for l_idx, line in enumerate(lines[:2]):
            total_lw = sum(x[2] for x in line) + (len(line) - 1) * 10
            bx = (CARD_W - total_lw) // 2
            by = start_y + l_idx * 40
            for title, col, bw in line:
                draw.rounded_rectangle(
                    [(bx, by), (bx + bw, by + 30)],
                    radius=15,
                    fill=(col[0], col[1], col[2], 42),
                    outline=(col[0], col[1], col[2], 170),
                    width=1,
                )
                draw.text((bx + bw // 2, by + 15), title, font=f_badge, fill=(255, 255, 255, 240), anchor="mm")
                bx += bw + 10

    # Нижний бренд-футер
    f_footer = _load_font(13, bold=True)
    draw.text((cx, CARD_H - 26), "★  FUTSAL SCOUT HUB  ·  EKATERINBURG 5x5  ★", font=f_footer, fill=(*accent, 145), anchor="mm")

    # Внутренняя и внешняя рамка карточки
    draw.rounded_rectangle([(10, 10), (CARD_W - 11, CARD_H - 11)], radius=RADIUS - 6, outline=(*border_col, 70), width=2)
    draw.rounded_rectangle([(2, 2), (CARD_W - 3, CARD_H - 3)], radius=RADIUS, outline=(*border_col, 255), width=5)

    canvas.alpha_composite(card_layer, (PAD, PAD))

    out = io.BytesIO()
    canvas.save(out, format="PNG", optimize=True)
    return out.getvalue()
