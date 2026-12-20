# travel_map.py — места на карте: под постом канала и у каждого читателя.
#
# Три вещи, и все про одно — «где это».
#
# 1. Под постом «🌍 Путешествия» — кнопка «🗺 На карте». Координаты бот
#    ищет сам по названию места (OpenStreetMap) и запоминает: один запрос
#    на место за всю жизнь. Не нашлось — кнопка открывает поиск по
#    названию, это хуже точки, но лучше, чем ничего.
#
# 2. Личная карта читателя — мини-приложение в Телеграме. На ней места из
#    канала, под которыми человек нажал «📍 Я здесь был», и места, которые
#    он добавил сам: геопозиция, пара строк, фото.
#
# 3. Свой рассказ человек может предложить в канал — с именем или без.
#    Владелице он приходит в личку с кнопками «Опубликовать / Не сейчас».
#    В канал попадает только одобренное: чужой текст от имени канала —
#    это ответственность канала, и решать её должен человек, а не счётчик.
#
# Кнопки под постами — только ссылки. Нажатие одного читателя не меняет
# ничего у остальных (правило 1 в CLAUDE.md).
import asyncio
import html
import json
import logging
import os
from urllib.parse import quote

import httpx
from aiogram import Router, F, Bot
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State
from aiogram.types import (Message, CallbackQuery, InlineKeyboardMarkup,
                           InlineKeyboardButton, WebAppInfo, ReplyKeyboardMarkup,
                           KeyboardButton, ReplyKeyboardRemove)

import config
import database

router = Router()
S = database.SCHEMA
B = InlineKeyboardButton

PAGE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "travel_map.html")
NOMINATIM = "https://nominatim.openstreetmap.org/search"
# OpenStreetMap просит назвать приложение в User-Agent. Название общее,
# без имён и адресов владелицы.
USER_AGENT = "AkcentTravelMap/1.0"
MAX_NAME = 80
MAX_STORY = 700
MAX_PLACES = 300       # больше на одной карте не нужно никому, а базе вредно

SHARE_NO, SHARE_NAME, SHARE_ANON = "no", "name", "anon"


async def ensure_tables():
    pool = await database.get_pool()
    async with pool.acquire() as conn:
        # Точка места из канала. geo_tried — искали ли вообще: без него
        # место, которого нет в OpenStreetMap, искалось бы при каждом посте.
        for col, kind in (("geo_lat", "DOUBLE PRECISION"), ("geo_lon", "DOUBLE PRECISION"),
                          ("geo_tried", "BOOLEAN NOT NULL DEFAULT FALSE")):
            await conn.execute(
                f"ALTER TABLE {S}.travel_places ADD COLUMN IF NOT EXISTS {col} {kind}")
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {S}.user_places (
            id SERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL,
            author TEXT,
            name TEXT NOT NULL,
            lat DOUBLE PRECISION NOT NULL,
            lon DOUBLE PRECISION NOT NULL,
            story TEXT,
            photo_file_id TEXT,
            share TEXT NOT NULL DEFAULT 'no',
            status TEXT NOT NULL DEFAULT 'private',
            channel_msg_id BIGINT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
        await conn.execute(
            f"CREATE INDEX IF NOT EXISTS user_places_user ON {S}.user_places (user_id)")


# ===================================================== координаты
async def search(*queries):
    """[(lat, lon, подпись)] — до пяти находок первого запроса, который
    что-то нашёл, самые значимые первыми.

    Запросов можно дать несколько: «Живерни, Франция» по-русски не
    находится, а без страны иногда находится. Не нашлось ничего или
    упала сеть — пустой список; кнопка тогда откроет поиск по названию
    в Яндекс Картах, а они русские названия понимают лучше."""
    queries = [q.strip() for q in queries if (q or "").strip()]
    try:
        async with httpx.AsyncClient(timeout=8, headers={"User-Agent": USER_AGENT}) as client:
            for i, query in enumerate(queries):
                if i:
                    await asyncio.sleep(1.1)   # OpenStreetMap просит не чаще раза в секунду
                r = await client.get(NOMINATIM, params={
                    "q": query, "format": "jsonv2", "limit": 5, "accept-language": "ru"})
                r.raise_for_status()
                found = r.json()
                if found:
                    found.sort(key=lambda f: -float(f.get("importance") or 0))
                    return [(float(f["lat"]), float(f["lon"]), f.get("display_name", ""))
                            for f in found]
    except Exception as e:
        logging.info(f"Карта: «{queries[0] if queries else ''}» не нашлась ({e})")
    return []


async def geocode(*queries):
    """Лучшая находка (lat, lon, подпись) или None."""
    found = await search(*queries)
    return found[0] if found else None


async def place_point(place_id: int, country: str, place: str):
    """Точка места из канала. Ищется один раз и запоминается."""
    pool = await database.get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"SELECT geo_lat, geo_lon, geo_tried FROM {S}.travel_places WHERE id = $1", place_id)
        if not row:
            return None
        if row["geo_lat"] is not None:
            return row["geo_lat"], row["geo_lon"]
        if row["geo_tried"]:
            return None
        hit = await geocode(f"{place}, {country}" if country else place, place)
        await conn.execute(
            f"UPDATE {S}.travel_places SET geo_lat = $1, geo_lon = $2, geo_tried = TRUE "
            "WHERE id = $3", hit[0] if hit else None, hit[1] if hit else None, place_id)
    return (hit[0], hit[1]) if hit else None


def point_url(lat: float, lon: float) -> str:
    """Яндекс Карты с булавкой. Читатели в основном из России, и Яндекс у
    них открывается сразу в приложении."""
    return f"https://yandex.ru/maps/?pt={lon:.6f},{lat:.6f}&z=15&l=map"


def search_url(query: str) -> str:
    return "https://yandex.ru/maps/?text=" + quote(query, safe="")


async def post_row(place_id: int, country: str, place: str):
    """Ряд кнопок под постом путешествий: «На карте» и «Моя карта»."""
    try:
        point = await place_point(place_id, country, place)
    except Exception as e:
        logging.warning(f"Карта: точка места {place_id} не получена: {e}")
        point = None
    url = point_url(*point) if point else search_url(f"{place}, {country}".strip(", "))
    row = [B(text="🗺 На карте", url=url)]
    bot_name = (await database.get_setting("bot_username") or "").lstrip("@")
    if bot_name:
        row.append(B(text="🧭 Моя карта", url=f"https://t.me/{bot_name}?start=mymap"))
    return row


# ===================================================== данные карты
async def my_places(user_id: int):
    pool = await database.get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"SELECT id, name, lat, lon, story, status FROM {S}.user_places "
            f"WHERE user_id = $1 ORDER BY id DESC LIMIT {MAX_PLACES}", user_id)
    return [dict(r) for r in rows]


async def visited_places(user_id: int):
    """Места из канала, где человек нажал «📍 Я здесь был» и у которых
    есть точка."""
    pool = await database.get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"SELECT p.id, p.place, p.country_ru, p.geo_lat, p.geo_lon, p.geo_tried "
            f"FROM {S}.post_votes v JOIN {S}.travel_places p ON p.id = v.item_id "
            "WHERE v.section = 'travel' AND v.user_id = $1", user_id)
    out = []
    for r in rows:
        lat, lon = r["geo_lat"], r["geo_lon"]
        if lat is None and not r["geo_tried"]:
            point = await place_point(r["id"], r["country_ru"], r["place"])
            lat, lon = point if point else (None, None)
        if lat is not None:
            out.append({"id": r["id"], "name": r["place"], "country": r["country_ru"] or "",
                        "lat": lat, "lon": lon})
    return out


async def add_place(user_id, author, name, lat, lon, story, photo, share):
    pool = await database.get_pool()
    async with pool.acquire() as conn:
        return await conn.fetchval(
            f"INSERT INTO {S}.user_places (user_id, author, name, lat, lon, story, "
            "photo_file_id, share, status) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) RETURNING id",
            user_id, author, name[:MAX_NAME], lat, lon, (story or "")[:MAX_STORY] or None, photo,
            share, "private" if share == SHARE_NO else "pending")


async def get_place(place_id: int):
    pool = await database.get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(f"SELECT * FROM {S}.user_places WHERE id = $1", place_id)
    return dict(row) if row else None


async def delete_place(place_id: int, user_id: int) -> bool:
    pool = await database.get_pool()
    async with pool.acquire() as conn:
        done = await conn.execute(
            f"DELETE FROM {S}.user_places WHERE id = $1 AND user_id = $2", place_id, user_id)
    return done.endswith("1")


async def set_status(place_id: int, status: str, msg_id=None):
    pool = await database.get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            f"UPDATE {S}.user_places SET status = $1, channel_msg_id = COALESCE($2, channel_msg_id) "
            "WHERE id = $3", status, msg_id, place_id)


# ===================================================== мини-приложение
_page = None


def page() -> bytes:
    global _page
    if _page is None:
        with open(PAGE_PATH, "rb") as f:
            _page = f.read()
    return _page


def map_url() -> str:
    base = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")
    return f"{base}/map" if base else ""


async def handle_api(body: bytes) -> tuple:
    """POST /map/api. Каждый запрос подписан Телеграмом: карта — это где
    человек бывает, и чужую по номеру открыть нельзя."""
    import race
    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception:
        return 400, {"error": "bad json"}
    data = race.check_init_data(str(payload.get("initData", "")), config.TOKEN)
    if not data:
        return 403, {"error": "Откройте карту в Телеграме"}
    try:
        user_id = int(json.loads(data.get("user", "{}"))["id"])
    except Exception:
        return 403, {"error": "Откройте карту в Телеграме"}

    if payload.get("action") == "delete":
        try:
            ok = await delete_place(int(payload.get("id") or 0), user_id)
        except (TypeError, ValueError):
            ok = False
        return 200, {"ok": ok}

    mine = [{"id": p["id"], "name": p["name"], "lat": p["lat"], "lon": p["lon"],
             "story": p["story"] or "", "published": p["status"] == "published"}
            for p in await my_places(user_id)]
    visited = await visited_places(user_id)
    bot_name = (await database.get_setting("bot_username") or "").lstrip("@")
    return 200, {"mine": mine, "visited": visited,
                 "add": f"https://t.me/{bot_name}?start=addplace" if bot_name else ""}


# ===================================================== экраны в боте
HELLO = (
    "🧭 <b>Моя карта путешествий</b>\n\n"
    "На карте — места из канала, под которыми вы нажали «📍 Я здесь был», "
    "и места, которые вы добавили сами.\n\n"
    "Своё место — это точка на карте, пара строк о нём и фото. Лучшие "
    "рассказы выходят в канале «Акцент», но только если вы сами это разрешите.\n\n"
    "{count}"
)


async def _hello_kb():
    rows = []
    url = map_url()
    if url:
        rows.append([B(text="🗺 Открыть карту", web_app=WebAppInfo(url=url))])
    rows.append([B(text="➕ Добавить место", callback_data="tmap_add")])
    rows.append([B(text="📋 Мои места", callback_data="tmap_list")])
    rows.append([B(text="🔙 Путешествия", callback_data="sport_travel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _hello_text(user_id):
    mine = await my_places(user_id)
    visited = await visited_places(user_id)
    if not mine and not visited:
        count = "Пока на карте пусто — добавьте первое место."
    else:
        count = f"Отмечено: ваших мест — {len(mine)}, из канала — {len(visited)}."
    return HELLO.format(count=count)


async def _ensure_lang(user_id):
    try:
        if not await database.get_user_language(user_id):
            await database.set_user_language(user_id, "ru")
    except Exception:
        pass


@router.message(F.chat.type == "private", F.text.regexp(r"^/start\s+mymap"))
async def start_mymap(message: Message, state: FSMContext):
    await _ensure_lang(message.from_user.id)
    await state.clear()
    await message.answer(await _hello_text(message.from_user.id),
                         reply_markup=await _hello_kb(), parse_mode="HTML")


@router.callback_query(F.data == "tmap_open")
async def open_map(call: CallbackQuery, state: FSMContext):
    await call.answer()
    await state.clear()
    await call.message.answer(await _hello_text(call.from_user.id),
                              reply_markup=await _hello_kb(), parse_mode="HTML")


# ----------------------------------------------------- добавить место
class AddPlace(StatesGroup):
    where = State()
    name = State()
    story = State()
    photo = State()


WHERE_ASK = (
    "📍 <b>Где это?</b>\n\n"
    "Пришлите геопозицию: 📎 → «Геопозиция», точку можно передвинуть по карте.\n"
    "Или напишите название и город, например <code>Эрмитаж, Санкт-Петербург</code>.\n\n"
    "Дом и другие личные адреса лучше не отмечать: если рассказ выйдет в "
    "канале, точку увидят все."
)
HERE_KB = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="📍 Я сейчас здесь", request_location=True)],
              [KeyboardButton(text="Отмена")]],
    resize_keyboard=True, one_time_keyboard=True)
def SKIP_KB(what):
    return InlineKeyboardMarkup(inline_keyboard=[[
        B(text="⏭ Пропустить", callback_data=f"tmap_skip_{what}")]])


async def _ask_where(target, state: FSMContext):
    await state.clear()
    await state.set_state(AddPlace.where)
    await target.answer(WHERE_ASK, reply_markup=HERE_KB, parse_mode="HTML")


@router.message(F.chat.type == "private", F.text.regexp(r"^/start\s+addplace"))
async def start_addplace(message: Message, state: FSMContext):
    await _ensure_lang(message.from_user.id)
    await _ask_where(message, state)


@router.callback_query(F.data == "tmap_add")
async def add_start(call: CallbackQuery, state: FSMContext):
    await call.answer()
    await _ask_where(call.message, state)


@router.message(AddPlace.where, F.text == "Отмена")
@router.message(AddPlace.name, F.text == "Отмена")
async def add_cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Хорошо, не добавляю.", reply_markup=ReplyKeyboardRemove())
    await message.answer(await _hello_text(message.from_user.id),
                         reply_markup=await _hello_kb(), parse_mode="HTML")


@router.message(AddPlace.where, F.location)
async def add_location(message: Message, state: FSMContext):
    loc = message.location
    await state.update_data(lat=loc.latitude, lon=loc.longitude)
    await state.set_state(AddPlace.name)
    title = message.venue.title if message.venue else ""
    hint = f"\n\nИли оставьте как есть: <b>{html.escape(title)}</b> — напишите «да»." if title else ""
    if title:
        await state.update_data(venue=title)
    await message.answer("✍️ <b>Как называется место?</b>" + hint,
                         reply_markup=ReplyKeyboardRemove(), parse_mode="HTML")


@router.message(AddPlace.where, F.text.regexp(r"^[^/]"))
async def add_where_text(message: Message, state: FSMContext):
    """Название словами. Одно и то же название бывает у музея и у кафе на
    соседней улице («Эрмитаж, Санкт-Петербург» — пять мест), поэтому
    человек выбирает сам из трёх находок."""
    found = (await search(message.text))[:3]
    if not found:
        await message.answer("Не нашла такое место на карте. Напишите точнее — полное название "
                             "и город, или пришлите геопозицию через 📎.")
        return
    await state.update_data(options=[[lat, lon] for lat, lon, _ in found],
                            name=message.text.strip()[:MAX_NAME])
    rows = [[B(text="📍 " + _short(label), callback_data=f"tmap_pick_{i}")]
            for i, (_, _, label) in enumerate(found)]
    rows.append([B(text="Нет нужного — пришлю геопозицию", callback_data="tmap_pick_none")])
    await message.answer("Какое из этих мест?", reply_markup=ReplyKeyboardRemove())
    await message.answer("Выберите — или пришлите геопозицию через 📎.",
                         reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


def _short(label: str) -> str:
    """«Государственный Эрмитаж, 38 литА, Дворцовая набережная, …» → три
    первые части: на кнопке помещается около сорока знаков."""
    return ", ".join(x.strip() for x in label.split(",")[:3])[:60]


@router.callback_query(AddPlace.where, F.data.regexp(r"^tmap_pick_(\d|none)$"))
async def add_pick(call: CallbackQuery, state: FSMContext):
    await call.answer()
    raw = call.data.split("_")[2]
    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    if raw == "none":
        await call.message.answer("Пришлите геопозицию: 📎 → «Геопозиция», точку можно "
                                  "передвинуть по карте.", reply_markup=HERE_KB)
        return
    options = (await state.get_data()).get("options") or []
    if int(raw) >= len(options):
        return
    lat, lon = options[int(raw)]
    await state.update_data(lat=lat, lon=lon)
    await state.set_state(AddPlace.story)
    await _ask_story(call.message)


@router.message(AddPlace.name, F.text.regexp(r"^[^/]"))
async def add_name(message: Message, state: FSMContext):
    data = await state.get_data()
    name = message.text.strip()
    if name.lower() in ("да", "ок", "ok") and data.get("venue"):
        name = data["venue"]
    await state.update_data(name=name[:MAX_NAME])
    await state.set_state(AddPlace.story)
    await _ask_story(message)


async def _ask_story(message: Message):
    await message.answer(
        "📝 <b>Пара строк о месте</b> — чем запомнилось, что посоветуете тем, кто поедет.\n"
        f"До {MAX_STORY} знаков. Можно пропустить.",
        reply_markup=SKIP_KB("story"), parse_mode="HTML")


async def _ask_photo(message: Message, state: FSMContext):
    await state.set_state(AddPlace.photo)
    await message.answer("📷 <b>Фото места</b> — одно, ваше собственное. Можно пропустить.",
                         reply_markup=SKIP_KB("photo"), parse_mode="HTML")


SHARE_KB = InlineKeyboardMarkup(inline_keyboard=[
    [B(text="🔒 Только на моей карте", callback_data="tmap_share_no")],
    [B(text="📢 Предложить в канал с моим именем", callback_data="tmap_share_name")],
    [B(text="📢 Предложить в канал без имени", callback_data="tmap_share_anon")],
])


async def _ask_share(message: Message, state: FSMContext):
    await state.set_state(None)
    await message.answer(
        "📢 <b>Можно рассказать о месте в канале «Акцент»?</b>\n\n"
        "Лучшие рассказы читателей выходят в канале — с фото и точкой на карте. "
        "Если отберём ваш, я пришлю ссылку. На вашей карте место будет в любом случае.",
        reply_markup=SHARE_KB, parse_mode="HTML")


@router.message(AddPlace.story, F.text.regexp(r"^[^/]"))
async def add_story(message: Message, state: FSMContext):
    await state.update_data(story=message.text.strip()[:MAX_STORY])
    await _ask_photo(message, state)


@router.message(AddPlace.photo, F.photo)
async def add_photo(message: Message, state: FSMContext):
    await state.update_data(photo=message.photo[-1].file_id)
    await _ask_share(message, state)


@router.message(AddPlace.photo, F.text.regexp(r"^[^/]"))
async def add_photo_text(message: Message):
    await message.answer("Пришлите фотографию — или нажмите «Пропустить».",
                         reply_markup=SKIP_KB("photo"))


@router.callback_query(F.data.regexp(r"^tmap_skip_(story|photo)$"))
async def add_skip(call: CallbackQuery, state: FSMContext):
    await call.answer()
    data = await state.get_data()
    if "lat" not in data:
        await call.message.answer("Это добавление уже закончилось. Начните заново: /start mymap")
        return
    if call.data.endswith("story"):
        await _ask_photo(call.message, state)
    else:
        await _ask_share(call.message, state)


@router.callback_query(F.data.regexp(r"^tmap_share_(no|name|anon)$"))
async def add_share(call: CallbackQuery, state: FSMContext, bot: Bot):
    data = await state.get_data()
    if "lat" not in data or "name" not in data:
        await call.answer("Это добавление уже закончилось.", show_alert=True)
        return
    await call.answer()
    share = call.data.split("_")[2]
    author = call.from_user.full_name or "Читатель"
    place_id = await add_place(call.from_user.id, author, data["name"], data["lat"], data["lon"],
                               data.get("story"), data.get("photo"), share)
    await state.clear()
    note = {SHARE_NO: "Оно только на вашей карте.",
            SHARE_NAME: "Я покажу его владелице канала — если отберёт, пришлю ссылку на пост.",
            SHARE_ANON: "Я покажу его владелице канала — без вашего имени. "
                        "Если отберёт, пришлю ссылку на пост."}[share]
    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await call.message.answer(f"✅ <b>«{html.escape(data['name'])}» на вашей карте.</b>\n{note}",
                              reply_markup=await _hello_kb(), parse_mode="HTML")
    if share != SHARE_NO:
        await _to_owner(bot, place_id)


# ----------------------------------------------------- мои места
@router.callback_query(F.data == "tmap_list")
async def list_places(call: CallbackQuery):
    await call.answer()
    mine = await my_places(call.from_user.id)
    if not mine:
        await call.message.answer("Своих мест пока нет.",
                                  reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                                      [B(text="➕ Добавить место", callback_data="tmap_add")]]))
        return
    mark = {"published": "📢 ", "pending": "⏳ "}
    rows = [[B(text=mark.get(p["status"], "") + p["name"][:50], callback_data=f"tmap_one_{p['id']}")]
            for p in mine[:30]]
    rows.append([B(text="🔙 Моя карта", callback_data="tmap_open")])
    await call.message.answer("📋 <b>Мои места</b>\n📢 — вышло в канале, ⏳ — ждёт отбора.",
                              reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                              parse_mode="HTML")


def _card(p) -> str:
    lines = [f"📍 <b>{html.escape(p['name'])}</b>"]
    if p.get("story"):
        lines.append(html.escape(p["story"]))
    return "\n\n".join(lines)


@router.callback_query(F.data.regexp(r"^tmap_one_\d+$"))
async def one_place(call: CallbackQuery):
    await call.answer()
    p = await get_place(int(call.data.split("_")[2]))
    if not p or p["user_id"] != call.from_user.id:
        await call.message.answer("Этого места уже нет.")
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [B(text="🗺 На карте", url=point_url(p["lat"], p["lon"]))],
        [B(text="🗑 Удалить", callback_data=f"tmap_del_{p['id']}")],
        [B(text="🔙 Мои места", callback_data="tmap_list")]])
    if p["photo_file_id"]:
        await call.message.answer_photo(p["photo_file_id"], caption=_card(p)[:1024],
                                        reply_markup=kb, parse_mode="HTML")
    else:
        await call.message.answer(_card(p), reply_markup=kb, parse_mode="HTML")


@router.callback_query(F.data.regexp(r"^tmap_del_\d+$"))
async def del_place(call: CallbackQuery):
    ok = await delete_place(int(call.data.split("_")[2]), call.from_user.id)
    await call.answer("Удалила с карты." if ok else "Этого места уже нет.")
    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass


# ===================================================== отбор владелицей
async def _to_owner(bot: Bot, place_id: int):
    p = await get_place(place_id)
    if not p or not config.ADMIN_ID:
        return
    who = (f"автор: {html.escape(p['author'] or '?')}" if p["share"] == SHARE_NAME
           else f"автор просит без имени ({html.escape(p['author'] or '?')})")
    text = (f"🧭 <b>Читатель предлагает место в канал</b>\n{who}\n\n{_card(p)}")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [B(text="🗺 Где это", url=point_url(p["lat"], p["lon"]))],
        [B(text="📢 Опубликовать", callback_data=f"tmod_ok_{place_id}"),
         B(text="Не сейчас", callback_data=f"tmod_no_{place_id}")]])
    try:
        if p["photo_file_id"]:
            await bot.send_photo(config.ADMIN_ID, p["photo_file_id"], caption=text[:1024],
                                 reply_markup=kb, parse_mode="HTML")
        else:
            await bot.send_message(config.ADMIN_ID, text, reply_markup=kb, parse_mode="HTML")
    except Exception as e:
        logging.warning(f"Карта: место {place_id} владелице не ушло: {e}")


def channel_text(p) -> str:
    parts = ["🧭 <b>Место от читателя</b>", f"📍 {html.escape(p['name'])}"]
    if p.get("story"):
        parts.append(html.escape(p["story"]))
    if p["share"] == SHARE_NAME and p.get("author"):
        parts.append(f"— {html.escape(p['author'])}")
    return "\n\n".join(parts)


@router.callback_query(F.data.regexp(r"^tmod_(ok|no)_\d+$"))
async def moderate(call: CallbackQuery, bot: Bot):
    if not config.is_admin(call.from_user.id):
        await call.answer()
        return
    _, verdict, raw = call.data.split("_")
    p = await get_place(int(raw))
    if not p:
        await call.answer("Автор уже удалил это место.", show_alert=True)
        return
    if p["status"] == "published":
        await call.answer("Уже в канале.", show_alert=True)
        return
    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    if verdict == "no":
        await set_status(p["id"], "declined")
        await call.answer("Оставила только на карте автора.")
        return

    import digest
    chat, thread = await digest._target()
    if not chat:
        await call.answer("Канал для публикаций не задан.", show_alert=True)
        return
    rows = [[B(text="🗺 На карте", url=point_url(p["lat"], p["lon"]))]]
    bot_name = (await database.get_setting("bot_username") or "").lstrip("@")
    if bot_name:
        rows[0].append(B(text="🧭 Отметить своё место",
                         url=f"https://t.me/{bot_name}?start=addplace"))
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    text = channel_text(p)
    try:
        if p["photo_file_id"]:
            sent = await bot.send_photo(chat, p["photo_file_id"], caption=text[:1024],
                                        reply_markup=kb, parse_mode="HTML",
                                        message_thread_id=thread)
        else:
            sent = await bot.send_message(chat, text, reply_markup=kb, parse_mode="HTML",
                                          message_thread_id=thread, disable_web_page_preview=True)
    except Exception as e:
        logging.error(f"Карта: место {p['id']} не вышло в канал: {e}")
        await call.answer(f"Не вышло: {str(e)[:150]}", show_alert=True)
        return
    await set_status(p["id"], "published", sent.message_id)
    await call.answer("Опубликовала.")
    link = ""
    try:
        target = await bot.get_chat(chat)
        if target.username:
            link = f"https://t.me/{target.username}/{sent.message_id}"
    except Exception:
        pass
    try:
        await bot.send_message(
            p["user_id"],
            f"📢 Ваш рассказ о месте «{html.escape(p['name'])}» вышел в канале «Акцент». Спасибо!"
            + (f"\n{link}" if link else ""), parse_mode="HTML")
    except Exception as e:
        logging.info(f"Карта: автору {p['user_id']} не дошло: {e}")
