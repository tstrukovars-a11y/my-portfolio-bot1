# citynews.py — новости своего города, лично и по просьбе.
#
# Та же логика, что у погоды: в канале новость одного города для
# остальных — чужая. Поэтому городских новостей в канале нет, а в
# личке есть кнопка рядом с погодой. Место берём то же самое, которое
# человек уже назвал ради прогноза, и второй раз не спрашиваем.
#
# ЧТО ПОКАЗЫВАЕМ. Не заголовки. Заголовок написан, чтобы по нему
# нажали, и в ленте из пяти заголовков человек не узнаёт ничего —
# только получает пять обещаний. Bing News отдаёт в ленте настоящий
# кусок текста заметки; его и показываем, целиком и чужими словами,
# со ссылкой на издание. Переписывать чужой абзац своими словами
# здесь нечестно: это личная выжимка, а не публикация канала.
#
# ПОЧЕМУ BING, А НЕ GOOGLE NEWS. У Google в RSS описание — это тот же
# заголовок второй раз, ссылкой. Сводку по нему не напишешь, и
# городская лента выходила бы такой же крикливой, как та, которую мы
# уже переделывали в политике.
#
# ТОЧКУ НА КАРТЕ НЕ ХРАНИМ. Координаты округлены до сотой доли
# градуса ещё в weather.py — это около километра. Здесь нам хватает
# названия города, и адрес человека нам не нужен ни в каком виде.
import html
import logging
import re
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import httpx
from aiogram import Router, F
from aiogram.types import (Message, CallbackQuery, InlineKeyboardMarkup,
                           InlineKeyboardButton)

import database

router = Router()

SEARCH_URL = "https://www.bing.com/news/search"
REVERSE_URL = "https://nominatim.openstreetmap.org/reverse"

# Рынок Bing — по языку человека, а не по стране, где он находится.
# Русскоязычный в Тель-Авиве хочет читать про Тель-Авив по-русски, и
# ru-RU по запросу «Тель-Авив» отдаёт именно это.
MARKETS = {"ru": "ru-RU", "en": "en-US", "fr": "fr-FR", "he": "he-IL"}
DEFAULT_MARKET = "ru-RU"

SHOWN = 5              # больше пяти в личке уже лента, а не сводка
SNIPPET_MAX = 260      # столько текста заметки показываем
CACHE_TTL = 1800       # полчаса: городские новости выходят реже
FRESH_DAYS = 10        # позже этого «новость» новостью уже не зовётся
ENOUGH = 3             # меньше трёх — расширяем окно поиска

# Окно поиска у Bing. Без него по запросу «Химки» вылезает заметка
# про футбольный клуб годичной давности и трансляция октябрьского
# матча; с недельным окном — зацепинг, школьные перевозки и торги по
# эмблеме, то есть то, что в городе происходит сейчас.
WEEK = '&qft=interval%3d"7"'
MONTH = '&qft=interval%3d"8"'

# Nominatim просит представляться. Название приложения и больше
# ничего: ни почты владелицы, ни чего-либо о человеке, который нажал
# кнопку, туда не уходит.
AGENT = "AkcentChannelBot/1.0 (city news for subscribers)"

_cache = {}


def market_for(lang: str) -> str:
    return MARKETS.get((lang or "")[:2], DEFAULT_MARKET)


def city_of(label: str) -> str:
    """«Химки, Россия» → «Химки».

    Страна в запросе мешает: по «Париж, Франция» Bing ищет обе
    строки сразу и отдаёт обзоры страны вместо городских новостей.
    """
    return (label or "").split(",")[0].strip()


async def place_name(lat: float, lon: float, lang: str = "ru") -> str:
    """Город по координатам. Не вышло — пустая строка.

    Нужно потому, что кнопкой «отправить местоположение» приходит
    только точка, а по точке новости не поищешь. Заодно и погода
    перестаёт быть безымянной: раньше у таких людей в шапке прогноза
    города не было вовсе.
    """
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(REVERSE_URL, params={
                "format": "jsonv2", "lat": lat, "lon": lon,
                "zoom": 10, "accept-language": lang or "ru",
            }, headers={"User-Agent": AGENT})
            response.raise_for_status()
            found = response.json() or {}
    except Exception as e:
        logging.warning(f"Город по координатам не определился: {e}")
        return ""
    where = found.get("address") or {}
    for key in ("city", "town", "municipality", "village", "county"):
        if where.get(key):
            return str(where[key])[:40]
    return str(found.get("name") or "")[:40]


def _clean(raw: str) -> str:
    text = re.sub(r"<!\[CDATA\[|\]\]>", " ", raw or "")
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _tag(block: str, name: str) -> str:
    found = re.search(rf"<{name}[^>]*>(.*?)</{name}>", block or "", re.S)
    return _clean(found.group(1)) if found else ""


def unwrap(link: str) -> str:
    """Настоящий адрес заметки из ссылки-переходника Bing.

    Bing отдаёт в ленте свой bing.com/news/apiclick.aspx?...&url=…
    Так у всех пяти новостей источником оказывался «bing.com», и по
    ссылке человек шёл через счётчик. Настоящий адрес лежит внутри.
    """
    if "bing.com/news/apiclick" not in (link or ""):
        return link
    try:
        inside = urllib.parse.parse_qs(
            urllib.parse.urlparse(link).query).get("url") or []
    except ValueError:
        return link
    return inside[0] if inside and inside[0].startswith("http") else link


def _source(link: str) -> str:
    """Имя издания из адреса: ссылка должна говорить, куда ведёт."""
    try:
        host = urllib.parse.urlparse(link).netloc.lower()
    except ValueError:
        return "источник"
    host = re.sub(r"^(www|m|amp)\.", "", host)
    return host or "источник"


def _words(text: str) -> set:
    return set(re.findall(r"\w{4,}", (text or "").lower()))


def _same_story(one: str, two: str) -> bool:
    """Два заголовка про одно и то же событие.

    Одно событие приходит от трёх изданий подряд: «Скариоло
    согласовал переход в „Хапоэль“», «Скариоло согласовал переход в
    „Хапоэль“ на место Итудиса». В сводке из пяти строк три
    одинаковые — это ничего не сказать трижды.

    Считаем по доле общих слов, а не по первым буквам: издания
    переставляют слова и дописывают хвост, и любое сравнение строк
    такие пары пропускает.
    """
    a, b = _words(one), _words(two)
    if not a or not b:
        return False
    return len(a & b) / min(len(a), len(b)) >= 0.6


def _fresh(block: str) -> bool:
    """Заметка свежее FRESH_DAYS. Нет даты — пропускаем."""
    raw = _tag(block, "pubDate")
    if not raw:
        return True
    try:
        when = parsedate_to_datetime(raw)
    except Exception:
        return True
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - when < timedelta(days=FRESH_DAYS)


def parse(xml: str) -> list:
    """[(заголовок, текст, ссылка)] из ленты Bing News."""
    out = []
    for block in re.findall(r"<item>(.*?)</item>", xml or "", re.S):
        title = _tag(block, "title")
        link = unwrap(_tag(block, "link"))
        if not title or not link.startswith("http") or not _fresh(block):
            continue
        if any(_same_story(title, was) for was, _, _ in out):
            continue
        out.append((title, _tag(block, "description"), link))
    return out


BROWSER = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                         "AppleWebKit/537.36 (KHTML, like Gecko) "
                         "Chrome/140.0.0.0 Safari/537.36"}


async def _ask(city: str, market: str, window: str) -> list:
    # Окно приклеиваем к адресу строкой: httpx экранирует кавычки в
    # params, а Bing понимает qft только в своём виде.
    url = (f"{SEARCH_URL}?q={urllib.parse.quote(city)}"
           f"&format=RSS&setmkt={urllib.parse.quote(market)}{window}")
    async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
        response = await client.get(url, headers=BROWSER)
        response.raise_for_status()
        return parse(response.text)


async def fetch(city: str, market: str) -> list:
    """Сначала неделя, потом месяц, потом без окна.

    В большом городе недели хватает с запасом. В маленьком за неделю
    не наберётся ничего, и пустая сводка там — это не «тихо было», а
    «мы плохо поискали».
    """
    hit = _cache.get((city, market))
    if hit and time.time() - hit[0] < CACHE_TTL:
        return hit[1]
    rows = []
    for window in (WEEK, MONTH, ""):
        try:
            rows = await _ask(city, market, window)
        except Exception as e:
            logging.warning(f"Новости города «{city}» не пришли: {e}")
            return []
        if len(rows) >= ENOUGH:
            break
    _cache[(city, market)] = (time.time(), rows)
    return rows


def post_text(city: str, rows: list) -> str:
    """Готовая сводка. Пусто — значит показывать нечего."""
    if not rows:
        return ""
    lines = [f"📰 <b>Новости · {html.escape(city)}</b>", ""]
    for title, body, link in rows[:SHOWN]:
        text = body if len(body) > len(title) else ""
        if len(text) > SNIPPET_MAX:
            text = text[:SNIPPET_MAX].rsplit(" ", 1)[0] + "…"
        lines.append(f"• <b>{html.escape(title)}</b>")
        if text:
            lines.append(html.escape(text))
        lines.append(f'<a href="{html.escape(link)}">{html.escape(_source(link))}</a>')
        lines.append("")
    return "\n".join(lines).rstrip()


def keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🔄 Обновить", callback_data="city_news"),
        InlineKeyboardButton(text="🌦 Погода", callback_data="wx_again")],
        [InlineKeyboardButton(text="📍 Сменить место",
                              callback_data="wx_change")]])


async def send(target, user_id: int) -> bool:
    """Сводка по сохранённому месту. False — места ещё нет."""
    import weather
    place = await weather._place(user_id)
    if not place:
        return False
    lat, lon, label = place

    lang = await database.get_user_language(user_id) or "ru"
    city = city_of(label)
    if not city:
        # Человек присылал точку кнопкой — названия у нас не было.
        city = await place_name(lat, lon, lang)
        if city:
            await weather._save_place(user_id, lat, lon, city)
    if not city:
        await target.answer(
            "Не поняла, что это за город. Напишите его название — "
            "и новости, и погода будут по нему.")
        return True

    rows = await fetch(city, market_for(lang))
    text = post_text(city, rows)
    if not text:
        await target.answer(
            f"Про {html.escape(city)} за последние дни ничего не нашлось. "
            f"Это бывает у небольших городов — попробуйте позже.",
            reply_markup=keyboard())
        return True
    await target.answer(text, reply_markup=keyboard(),
                        disable_web_page_preview=True)
    return True


@router.callback_query(F.data == "city_news")
async def by_button(call: CallbackQuery):
    await call.answer("Смотрю…")
    if not await send(call.message, call.from_user.id):
        import weather
        await weather._ask_where(call.message, call.from_user.id)


@router.message(F.text.regexp(r"^/(новости|news)\b"))
async def by_command(message: Message):
    if not await send(message, message.from_user.id):
        import weather
        await weather._ask_where(message, message.from_user.id)
