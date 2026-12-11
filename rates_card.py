# rates_card.py — курсы и индексы картинкой, а не столбиками из текста.
#
# ПОЧЕМУ КАРТИНКА. График из знаков ▁▂▃ выглядит на каждом экране
# по-своему: в шрифте телефона половины этих знаков нет, система
# подставляет чужие, и у одного читателя выходит ровный график, у
# другого — белые кирпичи вразнобой, у третьего всё переносится на
# вторую строку и читается как второй график от своего нуля.
# Картинка одинакова везде.
#
# ПОЧЕМУ НЕ СВЕЧИ. У свечи четыре числа на день — открытие, максимум,
# минимум, закрытие. У нас по валютам только закрытие (ЕЦБ и ЦБ дают
# один курс в день), так что рисовать свечу просто не из чего. И даже
# будь данные: двадцать свечей шириной в сто пикселей на телефоне —
# это каша. Линия на таком размере читается, свеча нет.
#
# ЧЕСТНАЯ ШКАЛА. У прежних столбиков шкала бралась от минимума до
# максимума самого ряда — поэтому ЛЮБОЙ график упирался и в пол, и в
# потолок. Рубль с ростом 0.3% выглядел точь-в-точь как евро с ростом
# 2.5%, а валюта, стоящая на месте, — дикой пилой из шума в четвёртом
# знаке. Здесь у каждого графика подписаны его минимум и максимум за
# месяц: форма осталась, а обмана больше нет.
import io
import logging
import os
from datetime import datetime
from pathlib import Path

FONT_DIR = Path(__file__).parent / "data" / "fonts"

FONTS = (
    FONT_DIR / "DejaVuSans.ttf",
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
    Path("/System/Library/Fonts/Supplemental/Arial Unicode.ttf"),
)
BOLD = (
    FONT_DIR / "DejaVuSans-Bold.ttf",
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    Path("/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
)

# Цвета сняты с тёмной темы Telegram: картинка должна лежать в ленте
# своей, а не белым листом посреди тёмного чата. В светлой теме она
# читается как карточка — так же, как скриншот терминала.
BG = (23, 33, 43)
CARD = (30, 42, 54)
INK = (235, 240, 245)
MUTED = (131, 150, 168)
RULE = (46, 61, 77)
UP = (76, 187, 122)
DOWN = (232, 93, 85)
FLAT = (131, 150, 168)

WIDTH = 1080
PAD = 44
ROW_H = 150
GAP = 14
HEAD_H = 104
SECTION_H = 60
CHART_W = 340
CHART_H = 74
CHANGE_X = 300     # отступ колонки с процентами от левого края строки

_cache = {}


def _font(size: int, bold: bool = False):
    key = (size, bold)
    if key in _cache:
        return _cache[key]
    from PIL import ImageFont
    for path in (BOLD if bold else FONTS):
        try:
            if os.path.exists(path):
                _cache[key] = ImageFont.truetype(str(path), size)
                return _cache[key]
        except Exception:
            continue
    logging.error("Карточка курсов: шрифт с кириллицей не найден — "
                  "положите DejaVuSans.ttf в data/fonts/")
    try:
        _cache[key] = ImageFont.load_default(size)
    except TypeError:
        _cache[key] = ImageFont.load_default()
    return _cache[key]


def _money(value: float) -> str:
    """Курс и индекс пишутся по-разному: 0.9212, но 7 047."""
    if value >= 1000:
        return f"{value:,.0f}".replace(",", " ")
    return f"{value:.4f}" if value < 10 else f"{value:.2f}"


def _tone(change: float):
    return UP if change > 0.05 else (DOWN if change < -0.05 else FLAT)


def _mark(change: float) -> str:
    return "▲" if change > 0.05 else ("▼" if change < -0.05 else "=")


def _chart(draw, points, box, color):
    """Линия месяца с подписанными краями шкалы.

    Подписи — это и есть то, чего не могло быть у текстовых
    столбиков: без них любая линия выглядит одинаково драматично,
    хоть она про три процента, хоть про три сотых.
    """
    left, top, right, bottom = box
    low, high = min(points), max(points)
    span = high - low

    draw.line([(left, bottom), (right, bottom)], fill=RULE, width=2)

    if span <= 0:
        middle = (top + bottom) // 2
        draw.line([(left, middle), (right, middle)], fill=color, width=3)
        return

    step = (right - left) / max(len(points) - 1, 1)
    line = [(left + i * step,
             bottom - (v - low) / span * (bottom - top))
            for i, v in enumerate(points)]

    # Заливка под линией: на маленькой картинке она держит взгляд
    # лучше, чем сама линия в два пикселя.
    shade = tuple(round(c * 0.38 + b * 0.62)
                  for c, b in zip(color, CARD))
    draw.polygon(line + [(right, bottom), (left, bottom)], fill=shade)
    draw.line(line, fill=color, width=3, joint="curve")

    dot = line[-1]
    draw.ellipse([dot[0] - 5, dot[1] - 5, dot[0] + 5, dot[1] + 5], fill=color)

    small = _font(19)
    draw.text((right, top - 4), _money(high), font=small, fill=MUTED,
              anchor="rb")
    draw.text((right, bottom + 4), _money(low), font=small, fill=MUTED,
              anchor="rt")


def _row(draw, y, title, value, day, month, points):
    draw.rounded_rectangle([PAD, y, WIDTH - PAD, y + ROW_H], radius=18,
                           fill=CARD)

    inner = PAD + 28
    draw.text((inner, y + 30), title, font=_font(33, True), fill=INK)
    draw.text((inner, y + 78), _money(value), font=_font(40, True), fill=INK)

    # Сутки и месяц — двумя строками, а не одной. Одной строкой подпись
    # «за месяц +2.5%» заезжала под график: у «Dow Jones 49 149» левая
    # колонка шире, чем у «Евро», и общей ширины на всех не бывает.
    column = inner + CHANGE_X
    draw.text((column, y + 36), f"сутки   {_mark(day)} {abs(day):.2f}%",
              font=_font(25), fill=_tone(day))
    draw.text((column, y + 78), f"месяц   {month:+.1f}%",
              font=_font(25), fill=_tone(month))

    if points and len(points) > 1:
        right = WIDTH - PAD - 30
        top = y + 38
        _chart(draw, points, (right - CHART_W, top, right, top + CHART_H),
               _tone(month))


def _section(draw, y, text):
    draw.text((PAD + 4, y + 16), text, font=_font(27, True), fill=MUTED)


def card(currencies: list, indices: list, when: str = "") -> bytes:
    """PNG с курсами и индексами. Пусто — значит рисовать нечего.

    currencies / indices — [(подпись, значение, сутки %, месяц %, ряд)]
    """
    from PIL import Image, ImageDraw

    blocks = [b for b in (currencies, indices) if b]
    if not blocks:
        return b""

    height = (HEAD_H + PAD
              + sum(SECTION_H + len(b) * (ROW_H + GAP) for b in blocks))
    image = Image.new("RGB", (WIDTH, height), BG)
    draw = ImageDraw.Draw(image)

    draw.text((PAD + 4, PAD), "Курсы и индексы", font=_font(44, True),
              fill=INK)
    stamp = when or datetime.now().strftime("%d.%m.%Y")
    draw.text((WIDTH - PAD - 4, PAD + 14), stamp, font=_font(26),
              fill=MUTED, anchor="ra")

    y = HEAD_H
    for name, rows in (("ЗА ДОЛЛАР", currencies), ("ИНДЕКСЫ", indices)):
        if not rows:
            continue
        _section(draw, y, name)
        y += SECTION_H
        for title, value, day, month, points in rows:
            _row(draw, y, title, value, day, month, points)
            y += ROW_H + GAP

    out = io.BytesIO()
    image.save(out, format="PNG", optimize=True)
    return out.getvalue()


async def morning_card() -> bytes:
    """Картинка для утреннего выпуска. Пусто — значит не собралась."""
    currencies, board = [], []
    try:
        import fx_rates
        series = await fx_rates.fetch_series()
        for code, meta in fx_rates.CURRENCIES.items():
            points = [v for _, v in (series.get(code) or [])]
            if len(points) < 2:
                continue
            last, prev, first = points[-1], points[-2], points[0]
            # Без флага. В шрифте его нет, и Pillow рисует на его
            # месте два пустых квадрата — хуже, чем просто название.
            currencies.append((
                meta["ru"], last,
                (last - prev) / prev * 100 if prev else 0.0,
                (last - first) / first * 100 if first else 0.0,
                points))
    except Exception as e:
        logging.warning(f"Карточка: курсы не подоспели: {e}")

    try:
        import indices
        series = await indices.fetch_series()
        for symbol, meta in indices.INDICES.items():
            closes = series.get(symbol) or []
            if len(closes) < 2:
                continue
            day, month = indices.moves(closes)
            board.append((meta["ru"], closes[-1], day, month, closes))
    except Exception as e:
        logging.warning(f"Карточка: индексы не подоспели: {e}")

    if not currencies and not board:
        return b""
    try:
        return card(currencies, board)
    except Exception as e:
        logging.error(f"Карточка курсов не нарисовалась: {e}")
        return b""
