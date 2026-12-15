# parking.py — аренда машино-места между соседями. Свой бот.
#
# У одного место стоит пустым с девяти до семи, пока он на работе. У
# другого гости, и машину ставить некуда. Оба живут в одном доме и
# сидят в одном чате — но договориться там неудобно: сообщение тонет,
# непонятно, свободно ли сейчас, сколько стоит и кому переводить.
#
# Бот делает три вещи. Показывает только те места, которые свободны
# прямо сейчас — по графику владельца и без тех, что уже заняты.
# Считает, сколько стоит выбранное время. И ведёт отсчёт: оба видят,
# до скольки оплачено, и бот сам скажет, когда время выходит.
#
# ДЕНЬГИ. Арендатор переводит владельцу места напрямую, по СБП, на
# номер из бота. Бот перевода не видит — поэтому отсчёт начинается,
# когда владелец нажал «деньги пришли». Посредником в платеже сервис
# не становится: для этого нужны договор с платёжным провайдером и
# статус, а так деньги идут от соседа к соседу.
#
# ТОЛЬКО СОСЕДИ. Бот работает для домовых чатов, которые подключила
# владелица сервиса. Сдать место или снять его может только тот, кто
# состоит в таком чате, — Телеграм отвечает на это сам, бот спрашивает
# его при каждом действии. Иначе любой с ботом в руках выставил бы
# несуществующее место и собрал переводы. Каждый видит места только
# своего дома; ушёл из чата — его места пропадают из списка. А о каждом
# новом месте бот пишет в домовой чат: сосед, которого никто не знает,
# виден всем сразу.
#
# Комиссия сервиса берётся с владельца места, а не с перевода. Владелец
# заранее пополняет баланс, и при каждой подтверждённой сделке с него
# списывается процент. Не хватает на сделку — такого варианта времени
# арендатор просто не увидит: обещать место, которое владелец не сможет
# подтвердить, хуже, чем не показывать его.
import asyncio
import html
import logging
import math
import re
from datetime import datetime, timedelta, timezone

from aiogram import Router, F, Bot
from aiogram.types import (Message, CallbackQuery, InlineKeyboardMarkup,
                           InlineKeyboardButton, ReplyKeyboardMarkup,
                           KeyboardButton, ReplyKeyboardRemove)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

import config
import database

router = Router()

BOT = {"bot": None, "username": ""}

FEE_KEY = "park_fee_percent"       # процент сервиса
PAY_KEY = "park_pay_hint"          # куда владельцы переводят пополнение
TZ_KEY = "park_tz"                 # смещение от UTC в часах
HOUSES_KEY = "park_houses"         # подключённые домовые чаты: {id: название}
MEMBER_TTL = 30 * 60               # сколько помним ответ «состоит в чате»
FEE_DEFAULT = 10
HOLD_MINUTES = 20                  # сколько заявка ждёт ответа владельца
WARN_MINUTES = 15                  # за сколько до конца напомнить
HOUR_CHOICES = (1, 2, 3, 4, 6, 8, 12)

WAIT, ACTIVE, DONE, GONE = "wait", "active", "done", "gone"

DAY_NAMES = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


def attach(bot: Bot, username: str):
    BOT["bot"], BOT["username"] = bot, username or ""


def rub(n) -> str:
    return f"{int(n or 0):,}".replace(",", " ") + " ₽"


# =====================================================================
# ЧИСТЫЕ ВЫЧИСЛЕНИЯ — без базы, проверяются тестами
# =====================================================================

def price_for(hours: int, free_hours: int, price: int) -> int:
    """«Час бесплатно, дальше по 1000» — бесплатные часы вычитаются
    из начала, остальные оплачиваются целиком."""
    return max(0, int(hours) - int(free_hours or 0)) * int(price or 0)


def fee_for(amount: int, percent: int) -> int:
    """Комиссия сервиса, вверх до рубля. Бесплатная аренда — без неё."""
    if amount <= 0 or percent <= 0:
        return 0
    return math.ceil(amount * percent / 100)


def schedule_label(days: str, hour_from: int, hour_to: int) -> str:
    days = days or "1234567"
    if days == "1234567":
        part = "каждый день"
    elif days == "12345":
        part = "будни"
    elif days == "67":
        part = "выходные"
    else:
        part = ", ".join(DAY_NAMES[int(d) - 1] for d in days)
    if hour_from == hour_to or (hour_from == 0 and hour_to == 24):
        return f"{part}, круглосуточно"
    return f"{part}, {hour_from:02d}:00–{hour_to % 24:02d}:00"


DAY_WORDS = {"пн": 1, "вт": 2, "ср": 3, "чт": 4, "пт": 5, "сб": 6, "вс": 7}


def parse_schedule(text: str):
    """«пн-пт 9-19», «выходные 10:00–22:00», «каждый день 20-8».

    (дни, с какого часа, до какого) или None. Ночной график, где конец
    раньше начала, — законный: место свободно с вечера до утра.
    """
    low = (text or "").lower().replace("—", "-").replace("–", "-")
    days = ""
    if "будн" in low:
        days = "12345"
    elif "выходн" in low:
        days = "67"
    elif "кажд" in low or "ежедн" in low or "все дни" in low:
        days = "1234567"
    else:
        span = re.search(r"\b(пн|вт|ср|чт|пт|сб|вс)\s*-\s*(пн|вт|ср|чт|пт|сб|вс)\b", low)
        if span:
            a, b = DAY_WORDS[span.group(1)], DAY_WORDS[span.group(2)]
            days = "".join(str(d) for d in range(a, b + 1)) if a <= b else \
                "".join(str(d) for d in list(range(a, 8)) + list(range(1, b + 1)))
        else:
            found = [DAY_WORDS[w] for w in re.findall(r"\b(пн|вт|ср|чт|пт|сб|вс)\b", low)]
            days = "".join(str(d) for d in sorted(set(found)))
    if not days:
        days = "1234567"

    if "круглосуточ" in low:
        return days, 0, 24
    hours = re.search(r"(\d{1,2})(?::\d{2})?\s*-\s*(\d{1,2})(?::\d{2})?", low)
    if not hours:
        return None
    a, b = int(hours.group(1)), int(hours.group(2))
    if not (0 <= a <= 24 and 0 <= b <= 24) or a == b:
        return None
    return days, a, b


def minutes_left(days: str, hour_from: int, hour_to: int, now: datetime) -> int:
    """Сколько минут место ещё доступно, если начать сейчас. 0 — закрыто.

    День смотрим по началу окна: ночной график «пн-пт 20-8» открывается
    в пятницу вечером и законно длится до субботнего утра.
    """
    days = days or "1234567"
    if hour_from == 0 and hour_to == 24 or hour_from == hour_to:
        if str(now.isoweekday()) not in days:
            return 0
        # Круглосуточно: до конца последнего подряд идущего дня.
        end = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        while str(end.isoweekday()) in days and end - now < timedelta(days=7):
            end += timedelta(days=1)
        return int((end - now).total_seconds() // 60)

    today = now.replace(minute=0, second=0, microsecond=0)
    candidates = []
    for shift in (0, -1):
        start_day = today.replace(hour=0) + timedelta(days=shift)
        if str(start_day.isoweekday()) not in days:
            continue
        start = start_day.replace(hour=hour_from)
        end = start_day.replace(hour=0) + timedelta(hours=hour_to)
        if hour_to <= hour_from:
            end += timedelta(days=1)
        candidates.append((start, end))
    for start, end in candidates:
        if start <= now < end:
            return int((end - now).total_seconds() // 60)
    return 0


def hour_options(spot: dict, now: datetime, balance: int, percent: int) -> list:
    """[(часы, к оплате, комиссия)] — что можно выбрать прямо сейчас.

    Режем по двум границам: по графику владельца и по его балансу —
    вариант, комиссию за который владелец не покроет, он подтвердить не
    сможет, и арендатор зря прождёт.
    """
    left = minutes_left(spot["days"], spot["hour_from"], spot["hour_to"], now)
    out = []
    for hours in HOUR_CHOICES:
        if hours * 60 > left:
            break
        amount = price_for(hours, spot["free_hours"], spot["price"])
        fee = fee_for(amount, percent)
        if fee > balance:
            break
        out.append((hours, amount, fee))
    return out


def left_label(ends_at: datetime, now: datetime) -> str:
    minutes = max(0, int((ends_at - now).total_seconds() // 60))
    hours, rest = divmod(minutes, 60)
    if hours and rest:
        return f"{hours} ч {rest} мин"
    return f"{hours} ч" if hours else f"{rest} мин"


# =====================================================================
# БАЗА
# =====================================================================

S = database.SCHEMA


async def ensure_tables():
    pool = await database.get_pool()
    if not pool:
        return
    async with pool.acquire() as conn:
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {S}.park_people (
            user_id BIGINT PRIMARY KEY, name TEXT, phone TEXT, username TEXT)""")
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {S}.park_spots (
            id SERIAL PRIMARY KEY,
            owner_id BIGINT NOT NULL,
            place TEXT, floor TEXT, landmark TEXT,
            days TEXT DEFAULT '1234567',
            hour_from INT DEFAULT 0, hour_to INT DEFAULT 24,
            free_hours INT DEFAULT 0, price INT DEFAULT 0,
            active BOOLEAN DEFAULT TRUE,
            created_at TIMESTAMP DEFAULT NOW())""")
        await conn.execute(f"ALTER TABLE {S}.park_spots "
                           f"ADD COLUMN IF NOT EXISTS house_id BIGINT")
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {S}.park_rents (
            id SERIAL PRIMARY KEY,
            spot_id INT NOT NULL,
            owner_id BIGINT NOT NULL,
            renter_id BIGINT NOT NULL,
            hours INT, amount INT, fee INT,
            status TEXT DEFAULT 'wait',
            created_at TIMESTAMP,
            starts_at TIMESTAMP, ends_at TIMESTAMP,
            ext_hours INT DEFAULT 0, ext_amount INT DEFAULT 0, ext_fee INT DEFAULT 0,
            counter_msg BIGINT, warned BOOLEAN DEFAULT FALSE)""")
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {S}.park_wallet (
            owner_id BIGINT PRIMARY KEY, balance INT DEFAULT 0,
            earned INT DEFAULT 0)""")
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {S}.park_topups (
            id SERIAL PRIMARY KEY, owner_id BIGINT, amount INT,
            status TEXT DEFAULT 'wait', created_at TIMESTAMP DEFAULT NOW())""")


async def _one(sql, *args):
    pool = await database.get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(sql, *args)
    return dict(row) if row else None


async def _all(sql, *args):
    pool = await database.get_pool()
    async with pool.acquire() as conn:
        return [dict(r) for r in await conn.fetch(sql, *args)]


async def _run(sql, *args):
    pool = await database.get_pool()
    async with pool.acquire() as conn:
        return await conn.execute(sql, *args)


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def tz_hours() -> int:
    try:
        return int(await database.get_setting(TZ_KEY) or 3)
    except ValueError:
        return 3


async def local_now() -> datetime:
    return utcnow() + timedelta(hours=await tz_hours())


async def to_local(moment: datetime) -> datetime:
    return moment + timedelta(hours=await tz_hours())


async def percent() -> int:
    try:
        return max(0, min(50, int(await database.get_setting(FEE_KEY) or FEE_DEFAULT)))
    except ValueError:
        return FEE_DEFAULT


async def person(user_id: int):
    return await _one(f"SELECT * FROM {S}.park_people WHERE user_id=$1", user_id)


async def save_person(user, phone: str = None):
    await _run(
        f"""INSERT INTO {S}.park_people (user_id, name, phone, username)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (user_id) DO UPDATE SET name=EXCLUDED.name,
                username=EXCLUDED.username,
                phone=COALESCE(EXCLUDED.phone, {S}.park_people.phone)""",
        user.id, (user.full_name or "")[:80], phone, user.username or "")


async def balance(owner_id: int) -> int:
    row = await _one(f"SELECT balance FROM {S}.park_wallet WHERE owner_id=$1", owner_id)
    return row["balance"] if row else 0


async def charge(owner_id: int, fee: int):
    """Списать комиссию с владельца и записать её в копилку сервиса.

    Копилка — строка кошелька с номером 0. Заводится при первой же
    комиссии, откуда бы она ни пришла: из аренды или из продления.
    """
    if fee <= 0:
        return
    await _run(f"""INSERT INTO {S}.park_wallet (owner_id, balance) VALUES ($1, 0)
                   ON CONFLICT (owner_id) DO NOTHING""", owner_id)
    await _run(f"UPDATE {S}.park_wallet SET balance = balance - $2 WHERE owner_id=$1",
               owner_id, fee)
    await _run(f"""INSERT INTO {S}.park_wallet (owner_id, balance, earned)
                   VALUES (0, 0, $1) ON CONFLICT (owner_id)
                   DO UPDATE SET earned = {S}.park_wallet.earned + $1""", fee)


async def spot(spot_id: int):
    return await _one(f"SELECT * FROM {S}.park_spots WHERE id=$1", spot_id)


# ---------------------------------------------------------------------
# ДОМА: кто сосед, а кто нет
# ---------------------------------------------------------------------

_members = {}        # (чат, человек) → (состоит ли, до какого времени помним)


async def houses() -> dict:
    """Подключённые домовые чаты: {номер чата: название}."""
    import json
    try:
        raw = json.loads(await database.get_setting(HOUSES_KEY) or "{}")
        return {int(k): v for k, v in raw.items()}
    except (ValueError, TypeError):
        return {}


async def save_houses(found: dict):
    import json
    await database.set_setting(
        HOUSES_KEY, json.dumps({str(k): v for k, v in found.items()},
                               ensure_ascii=False))


def forget_member(chat_id: int = None, user_id: int = None):
    for key in list(_members):
        if (chat_id is None or key[0] == chat_id) and \
                (user_id is None or key[1] == user_id):
            _members.pop(key, None)


async def is_member(chat_id: int, user_id: int) -> bool:
    """Состоит ли человек в чате — по словам Телеграма, а не по анкете.

    Ответ помним полчаса: список мест спрашивает про каждого владельца,
    и ходить в Телеграм за каждым при каждом открытии незачем.
    """
    import time
    key = (chat_id, user_id)
    kept = _members.get(key)
    if kept and kept[1] > time.time():
        return kept[0]
    ok = False
    try:
        m = await BOT["bot"].get_chat_member(chat_id, user_id)
        ok = m.status in ("member", "administrator", "creator") or \
            (m.status == "restricted" and getattr(m, "is_member", False))
    except Exception as e:
        # Бота убрали из чата или чата больше нет — значит, и соседей нет.
        logging.info(f"Парковка: не узнала, состоит ли {user_id} в {chat_id}: {e}")
    _members[key] = (ok, time.time() + MEMBER_TTL)
    return ok


async def houses_of(user_id: int) -> dict:
    """Дома человека: {номер чата: название}. Владелица видит все."""
    found = await houses()
    if config.is_admin(user_id):
        return found
    return {cid: title for cid, title in found.items()
            if await is_member(cid, user_id)}


NOT_NEIGHBOUR = ("🏠 Парковка — только для соседей.\n\n"
                 "Бот не нашёл вас ни в одном подключённом домовом чате. "
                 "Если вы живёте в доме — вступите в его чат и нажмите /start "
                 "снова.")
NO_HOUSES = ("🏠 Парковка ещё не подключена ни к одному домовому чату.\n\n"
             "Добавьте бота в чат дома и напишите там /дом.")


async def neighbour(target, user_id: int):
    """Дома человека — или отказ на экране и None."""
    if not await houses():
        await target.answer(NO_HOUSES)
        return None
    mine = await houses_of(user_id)
    if not mine:
        await target.answer(NOT_NEIGHBOUR)
        return None
    return mine


async def house_of_spot(sp: dict, user_id: int) -> str:
    """Название дома места, если и смотрящий, и владелец в его чате.

    Пусто — значит, человеку это место недоступно: он не сосед, или
    владелец уже ушёл из чата. Проверяем на каждом шаге, а не только в
    списке: кнопка из старого сообщения живёт долго.
    """
    house = sp.get("house_id")
    title = (await houses()).get(house)
    if not title:
        return ""
    if not config.is_admin(user_id) and not await is_member(house, user_id):
        return ""
    if not await is_member(house, sp["owner_id"]):
        return ""
    return title


async def busy_spots() -> set:
    rows = await _all(f"SELECT spot_id FROM {S}.park_rents "
                      f"WHERE status IN ('wait', 'active')")
    return {r["spot_id"] for r in rows}


async def free_now(viewer: int, house_ids) -> list:
    """Места, которые можно взять прямо сейчас: (место, варианты часов).

    Только в домах смотрящего — и только у тех владельцев, кто всё ещё
    в чате дома: ушёл из чата — место пропало.
    """
    now = await local_now()
    pct = await percent()
    busy = await busy_spots()
    out = []
    for sp in await _all(f"SELECT * FROM {S}.park_spots WHERE active ORDER BY id"):
        if sp["id"] in busy or sp["owner_id"] == viewer:
            continue
        if sp.get("house_id") not in house_ids:
            continue
        if not await is_member(sp["house_id"], sp["owner_id"]):
            continue
        options = hour_options(sp, now, await balance(sp["owner_id"]), pct)
        if options:
            out.append((sp, options))
    return out


async def rent(rent_id: int):
    return await _one(f"SELECT * FROM {S}.park_rents WHERE id=$1", rent_id)


# =====================================================================
# ОБЩЕЕ
# =====================================================================

PHONE_KB = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="📱 Отправить мой номер", request_contact=True)]],
    resize_keyboard=True, one_time_keyboard=True)


def spot_line(sp: dict) -> str:
    bits = [f"№ {html.escape(sp['place'] or '?')}"]
    if sp.get("floor"):
        bits.append(f"{html.escape(sp['floor'])} этаж")
    if sp.get("landmark"):
        bits.append(html.escape(sp["landmark"]))
    return " · ".join(bits)


def tariff_line(sp: dict) -> str:
    if not sp["price"]:
        return "бесплатно"
    if sp["free_hours"]:
        return f"{sp['free_hours']} ч бесплатно, дальше {rub(sp['price'])}/ч"
    return f"{rub(sp['price'])}/ч"


def contact_line(p: dict, house: str = "") -> str:
    if not p:
        return "—"
    bits = [html.escape(p.get("name") or "сосед")]
    if p.get("phone"):
        bits.append(f"<code>{html.escape(p['phone'])}</code>")
    if p.get("username"):
        bits.append(f"@{html.escape(p['username'])}")
    line = " · ".join(bits)
    if house:
        line += f"\n✅ состоит в чате «{html.escape(house)}»"
    return line


def home_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔎 Найти место", callback_data="p_find")],
        [InlineKeyboardButton(text="🅿️ Сдать своё место", callback_data="p_new")],
        [InlineKeyboardButton(text="📋 Мои места", callback_data="p_mine"),
         InlineKeyboardButton(text="⏱ Мои аренды", callback_data="p_rents")],
        [InlineKeyboardButton(text="💰 Баланс владельца", callback_data="p_wallet")]])


HOME = ("🚗 <b>Парковка соседей</b>\n\n"
        "Здесь видны места, которые свободны прямо сейчас, — и можно сдать "
        "своё, пока оно пустует.\n\n"
        "Оплата — переводом владельцу места напрямую. Отсчёт времени "
        "начинается, когда владелец подтвердит, что деньги пришли.")


@router.message(F.chat.type.in_({"group", "supergroup"}),
                F.text.regexp(r"^/(start|парковка|parking)(@\w+)?(\s|$)"))
async def in_group(message: Message):
    """В домовом чате — одна кнопка, а не меню.

    Списки и заявки в общем чате превратили бы его в ленту объявлений,
    и бота выгнали бы оттуда через день. Всё остальное — в личке.
    """
    link = f"https://t.me/{BOT['username']}?start=go" if BOT["username"] else ""
    if not link:
        return
    if message.chat.id not in await houses():
        await message.answer("🏠 Этот чат ещё не подключён к парковке. "
                             "Администратор чата — напишите /дом.")
        return
    count = len(await free_now(0, {message.chat.id}))
    await message.answer(
        f"🚗 Свободных мест сейчас: {count}. Снять или сдать — в личке с ботом.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Открыть парковку", url=link)]]))


@router.message(F.chat.type.in_({"group", "supergroup"}),
                F.text.regexp(r"^/(дом|house)(@\w+)?(\s|$)"))
async def bind_house(message: Message):
    """Подключить домовой чат.

    Сама владелица сервиса подключает сразу. Администратор чата —
    через её подтверждение: иначе мошенник завёл бы свой «домовой» чат,
    позвал туда настоящих соседей и сдавал бы им несуществующие места.
    """
    chat, user = message.chat, message.from_user
    found = await houses()
    off = message.text.split()[1:2] == ["выкл"]
    if config.is_admin(user.id):
        if off:
            found.pop(chat.id, None)
            await save_houses(found)
            await message.answer("🏠 Чат отключён от парковки.")
            return
        found[chat.id] = chat.title or "Домовой чат"
        await save_houses(found)
        await message.answer(
            "✅ Чат подключён. Сдавать и снимать места смогут только его "
            "участники, и только у соседей из этого чата.")
        return
    try:
        me = await BOT["bot"].get_chat_member(chat.id, user.id)
        chat_admin = me.status in ("administrator", "creator")
    except Exception:
        chat_admin = False
    if not chat_admin:
        await message.answer("Подключить чат к парковке может его администратор.")
        return
    if chat.id in found:
        await message.answer("✅ Этот чат уже подключён.")
        return
    if not config.ADMIN_ID:
        await message.answer("Подключение сейчас недоступно — напишите владелице сервиса.")
        return
    try:
        count = await BOT["bot"].get_chat_member_count(chat.id)
    except Exception:
        count = "?"
    try:
        await BOT["bot"].send_message(
            config.ADMIN_ID,
            f"🏠 Подключить к парковке чат «{html.escape(chat.title or '')}»?\n"
            f"Участников: {count}\n"
            f"Просит: {html.escape(user.full_name or '')}"
            + (f" (@{html.escape(user.username)})" if user.username else ""),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="✅ Подключить", callback_data=f"p_hok_{chat.id}"),
                InlineKeyboardButton(text="❌ Нет", callback_data=f"p_hno_{chat.id}")]]))
        await message.answer("📨 Запрос отправлен владелице сервиса. Как только "
                             "она подтвердит, бот напишет сюда.")
    except Exception as e:
        logging.warning(f"Парковка: запрос на подключение чата не ушёл: {e}")
        await message.answer("Запрос не отправился — напишите владелице сервиса.")


@router.callback_query(F.data.startswith("p_hok_") | F.data.startswith("p_hno_"))
async def decide_house(call: CallbackQuery):
    if not config.is_admin(call.from_user.id):
        await call.answer()
        return
    chat_id = int(call.data[len("p_hok_"):])
    ok = call.data.startswith("p_hok_")
    await call.message.edit_reply_markup(reply_markup=None)
    if not ok:
        await call.answer("Отказано")
        try:
            await BOT["bot"].send_message(chat_id, "Подключение к парковке не подтверждено.")
        except Exception:
            pass
        return
    try:
        title = (await BOT["bot"].get_chat(chat_id)).title or "Домовой чат"
    except Exception:
        await call.answer("Бота уже нет в этом чате", show_alert=True)
        return
    found = await houses()
    found[chat_id] = title
    await save_houses(found)
    await call.answer("Подключено")
    try:
        await BOT["bot"].send_message(
            chat_id, "✅ Чат подключён к парковке. Сдавать и снимать места "
                     "могут только участники этого чата.")
    except Exception:
        pass


@router.message(F.chat.type == "private", F.text.regexp(r"^/(start|парковка|parking)\b"))
async def start(message: Message, state: FSMContext):
    await state.clear()
    await save_person(message.from_user)
    if not await neighbour(message, message.from_user.id):
        return
    await message.answer(HOME, reply_markup=home_kb())


@router.callback_query(F.data == "p_home")
async def back_home(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.answer()
    if not await neighbour(call.message, call.from_user.id):
        return
    await call.message.answer(HOME, reply_markup=home_kb())


# =====================================================================
# АРЕНДАТОР
# =====================================================================

@router.callback_query(F.data == "p_find")
async def find(call: CallbackQuery):
    await call.answer()
    mine = await neighbour(call.message, call.from_user.id)
    if not mine:
        return
    found = await free_now(call.from_user.id, set(mine))
    if not found:
        await call.message.answer(
            "Сейчас свободных мест нет. Загляните позже — места "
            "открываются по графику владельцев.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="🔄 Проверить ещё раз", callback_data="p_find")]]))
        return
    rows = [[InlineKeyboardButton(
        text=f"№ {sp['place']} · {sp['floor'] or '—'} эт. · {tariff_line(sp)}"[:64],
        callback_data=f"p_s_{sp['id']}")] for sp, _ in found]
    rows.append([InlineKeyboardButton(text="⇦", callback_data="p_home")])
    await call.message.answer(f"🔎 <b>Свободно сейчас: {len(found)}</b>",
                              reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.startswith("p_s_"))
async def spot_card(call: CallbackQuery):
    sp = await spot(int(call.data[len("p_s_"):]))
    await call.answer()
    if not sp or not await house_of_spot(sp, call.from_user.id):
        await call.message.answer("Это место вам недоступно.")
        return
    if sp["id"] in await busy_spots():
        await call.message.answer("Это место только что заняли.")
        return
    now = await local_now()
    options = hour_options(sp, now, await balance(sp["owner_id"]), await percent())
    if not options:
        await call.message.answer("Это место сейчас недоступно.")
        return
    left = minutes_left(sp["days"], sp["hour_from"], sp["hour_to"], now)
    rows = [[InlineKeyboardButton(
        text=f"{h} ч · {'бесплатно' if not amount else rub(amount)}",
        callback_data=f"p_h_{sp['id']}_{h}")] for h, amount, _ in options]
    rows.append([InlineKeyboardButton(text="⇦ К списку", callback_data="p_find")])
    await call.message.answer(
        f"🅿️ <b>{spot_line(sp)}</b>\n\n"
        f"Тариф: {tariff_line(sp)}\n"
        f"График: {schedule_label(sp['days'], sp['hour_from'], sp['hour_to'])}\n"
        f"Можно занять на {left_label(now + timedelta(minutes=left), now)}.\n\n"
        f"На сколько?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


class Renting(StatesGroup):
    phone = State()


@router.callback_query(F.data.startswith("p_h_"))
async def pick_hours(call: CallbackQuery, state: FSMContext):
    _, _, spot_id, hours = call.data.split("_")
    me = await person(call.from_user.id)
    if not me or not me.get("phone"):
        # Номер нужен владельцу: он увидит, кому сдал, и сможет
        # позвонить, если машина встала не туда.
        await call.answer()
        await state.set_state(Renting.phone)
        await state.update_data(spot=int(spot_id), hours=int(hours))
        await call.message.answer(
            "Владельцу нужен ваш номер — чтобы знать, кому сдал место. "
            "Нажмите кнопку внизу.", reply_markup=PHONE_KB)
        return
    await call.answer()
    await request(call.message, call.from_user, int(spot_id), int(hours))


@router.message(Renting.phone, F.contact)
async def got_phone(message: Message, state: FSMContext):
    await save_person(message.from_user, message.contact.phone_number)
    data = await state.get_data()
    await state.clear()
    await message.answer("Спасибо, номер сохранён.", reply_markup=ReplyKeyboardRemove())
    await request(message, message.from_user, data["spot"], data["hours"])


@router.message(Renting.phone)
async def need_button(message: Message):
    await message.answer("Нажмите кнопку «📱 Отправить мой номер» внизу экрана.",
                         reply_markup=PHONE_KB)


async def request(target, user, spot_id: int, hours: int):
    """Заявка владельцу. Место сразу пропадает из списка у остальных:
    иначе двое переведут деньги за одно и то же время."""
    sp = await spot(spot_id)
    if not sp or not sp["active"]:
        await target.answer("Место больше не сдаётся.")
        return
    house = await house_of_spot(sp, user.id)
    if not house:
        await target.answer("Это место вам недоступно: сдавать и снимать могут "
                            "только соседи из одного домового чата.")
        return
    now = await local_now()
    pct = await percent()
    options = {h: (a, f) for h, a, f in
               hour_options(sp, now, await balance(sp["owner_id"]), pct)}
    if hours not in options:
        await target.answer("Этот вариант уже недоступен. Откройте место заново.")
        return
    amount, fee = options[hours]

    row = await _one(
        f"""INSERT INTO {S}.park_rents
                (spot_id, owner_id, renter_id, hours, amount, fee, status, created_at)
            SELECT $1, $2, $3, $4, $5, $6, 'wait', $7
            WHERE NOT EXISTS (SELECT 1 FROM {S}.park_rents
                              WHERE spot_id=$1 AND status IN ('wait', 'active'))
            RETURNING id""",
        spot_id, sp["owner_id"], user.id, hours, amount, fee, utcnow())
    if not row:
        await target.answer("Это место только что заняли — выберите другое.")
        return

    owner = await person(sp["owner_id"])
    renter = await person(user.id)
    pay = (f"Переведите <b>{rub(amount)}</b> владельцу по СБП:\n"
           f"{contact_line(owner, house)}\n\n"
           f"Как только владелец подтвердит, что деньги пришли, начнётся "
           f"отсчёт {hours} ч." if amount else
           f"Это бесплатно. Ждём, пока владелец подтвердит — тогда начнётся "
           f"отсчёт {hours} ч.")
    await target.answer(
        f"📨 <b>Заявка отправлена</b>\n\n{spot_line(sp)}\n\n{pay}\n\n"
        f"<i>Если владелец не ответит за {HOLD_MINUTES} минут, заявка "
        f"снимется сама.</i>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✖️ Отменить заявку",
                                 callback_data=f"p_rc_{row['id']}")]]))

    ok_text = "✅ Деньги пришли" if amount else "✅ Разрешить"
    fee_line = (f"\nКомиссия сервиса {rub(fee)} спишется с вашего баланса при "
                f"подтверждении." if fee else "")
    try:
        await BOT["bot"].send_message(
            sp["owner_id"],
            f"🚗 <b>Хотят ваше место {spot_line(sp)}</b>\n\n"
            f"Кто: {contact_line(renter, house)}\n"
            f"На {hours} ч, к оплате {rub(amount)} на ваш номер.{fee_line}\n\n"
            f"Проверьте перевод и подтвердите.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=ok_text, callback_data=f"p_ok_{row['id']}")],
                [InlineKeyboardButton(text="❌ Отказать", callback_data=f"p_no_{row['id']}")]]))
    except Exception as e:
        logging.warning(f"Парковка: владелец {sp['owner_id']} не получил заявку: {e}")


@router.callback_query(F.data.startswith("p_rc_"))
async def renter_cancel(call: CallbackQuery):
    r = await rent(int(call.data[len("p_rc_"):]))
    if not r or r["renter_id"] != call.from_user.id or r["status"] != WAIT:
        await call.answer("Заявки уже нет")
        return
    await _run(f"UPDATE {S}.park_rents SET status='gone' WHERE id=$1", r["id"])
    await call.answer("Заявка снята")
    await call.message.edit_reply_markup(reply_markup=None)
    try:
        await BOT["bot"].send_message(r["owner_id"], "Сосед отменил заявку на ваше место.")
    except Exception:
        pass


# =====================================================================
# ВЛАДЕЛЕЦ: ПОДТВЕРЖДЕНИЕ
# =====================================================================

def counter_kb(rent_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Продлить на 1 ч", callback_data=f"p_ext_{rent_id}")],
        [InlineKeyboardButton(text="🏁 Уже уехал", callback_data=f"p_end_{rent_id}")]])


async def counter_text(r: dict, sp: dict) -> str:
    now = utcnow()
    ends = await to_local(r["ends_at"])
    return (f"⏱ <b>Место {spot_line(sp)}</b>\n\n"
            f"Оплачено до <b>{ends:%H:%M}</b> · осталось "
            f"{left_label(r['ends_at'], now)}.\n\n"
            f"<i>Обновляется само. За {WARN_MINUTES} минут до конца напомню.</i>")


@router.callback_query(F.data.startswith("p_ok_"))
async def owner_ok(call: CallbackQuery):
    r = await rent(int(call.data[len("p_ok_"):]))
    if not r or r["owner_id"] != call.from_user.id:
        await call.answer()
        return
    if r["status"] != WAIT:
        await call.answer("Заявка уже не ждёт", show_alert=True)
        return
    if r["fee"] and await balance(r["owner_id"]) < r["fee"]:
        await call.answer("На балансе не хватает на комиссию. Пополните — "
                          "«💰 Баланс владельца».", show_alert=True)
        return
    start_at = utcnow()
    ends_at = start_at + timedelta(hours=r["hours"])
    done = await _run(
        f"""UPDATE {S}.park_rents SET status='active', starts_at=$2, ends_at=$3
            WHERE id=$1 AND status='wait'""", r["id"], start_at, ends_at)
    if not done.endswith("1"):
        await call.answer("Заявка уже не ждёт", show_alert=True)
        return
    await charge(r["owner_id"], r["fee"])
    await call.answer("Подтверждено")
    await call.message.edit_reply_markup(reply_markup=None)

    sp = await spot(r["spot_id"])
    renter = await person(r["renter_id"])
    owner = await person(r["owner_id"])
    r = await rent(r["id"])
    ends = await to_local(ends_at)
    await call.message.answer(
        f"✅ Место сдано до <b>{ends:%H:%M}</b>.\n\nАрендатор: {contact_line(renter)}"
        + (f"\n\nКомиссия {rub(r['fee'])} списана с баланса." if r["fee"] else ""))
    try:
        sent = await BOT["bot"].send_message(
            r["renter_id"],
            f"✅ <b>Владелец подтвердил.</b> Место ваше.\n\n"
            f"{spot_line(sp)}\nВладелец: {contact_line(owner)}")
        counter = await BOT["bot"].send_message(
            r["renter_id"], await counter_text(r, sp), reply_markup=counter_kb(r["id"]))
        await _run(f"UPDATE {S}.park_rents SET counter_msg=$2 WHERE id=$1",
                   r["id"], counter.message_id)
    except Exception as e:
        logging.warning(f"Парковка: арендатор не узнал о подтверждении: {e}")


@router.callback_query(F.data.startswith("p_no_"))
async def owner_no(call: CallbackQuery):
    r = await rent(int(call.data[len("p_no_"):]))
    if not r or r["owner_id"] != call.from_user.id or r["status"] != WAIT:
        await call.answer("Заявка уже не ждёт")
        return
    await _run(f"UPDATE {S}.park_rents SET status='gone' WHERE id=$1", r["id"])
    await call.answer("Отказано")
    await call.message.edit_reply_markup(reply_markup=None)
    try:
        await BOT["bot"].send_message(
            r["renter_id"], "Владелец не смог сдать место. Если вы уже "
                            "перевели деньги — свяжитесь с ним, номер в заявке.")
    except Exception:
        pass


# =====================================================================
# АРЕНДАТОР: ПРОДЛИТЬ, ЗАКОНЧИТЬ
# =====================================================================

@router.callback_query(F.data.startswith("p_ext_"))
async def extend(call: CallbackQuery):
    r = await rent(int(call.data[len("p_ext_"):]))
    if not r or r["renter_id"] != call.from_user.id or r["status"] != ACTIVE:
        await call.answer("Аренда уже закончилась", show_alert=True)
        return
    if r["ext_hours"]:
        await call.answer("Продление уже ждёт ответа владельца", show_alert=True)
        return
    sp = await spot(r["spot_id"])
    ends_local = await to_local(r["ends_at"])
    if minutes_left(sp["days"], sp["hour_from"], sp["hour_to"],
                    ends_local - timedelta(minutes=1)) < 61:
        await call.answer("По графику владельца дальше место занимать нельзя.",
                          show_alert=True)
        return
    # Продление — тот же тариф с того часа, на котором остановились:
    # бесплатный час уже использован в начале.
    amount = price_for(r["hours"] + 1, sp["free_hours"], sp["price"]) - \
        price_for(r["hours"], sp["free_hours"], sp["price"])
    fee = fee_for(amount, await percent())
    if fee > await balance(r["owner_id"]):
        await call.answer("Владелец сейчас не может продлить. Спросите его напрямую.",
                          show_alert=True)
        return
    await _run(f"UPDATE {S}.park_rents SET ext_hours=1, ext_amount=$2, ext_fee=$3 "
               f"WHERE id=$1", r["id"], amount, fee)
    owner = await person(r["owner_id"])
    renter = await person(r["renter_id"])
    await call.answer("Запросила продление")
    await call.message.answer(
        f"➕ Продление на 1 ч — {rub(amount) if amount else 'бесплатно'}."
        + (f"\nПереведите владельцу: {contact_line(owner)}" if amount else "")
        + "\nОтсчёт продлится, когда владелец подтвердит.")
    try:
        await BOT["bot"].send_message(
            r["owner_id"],
            f"➕ {contact_line(renter)} просит продлить место {spot_line(sp)} на 1 ч"
            + (f", к оплате {rub(amount)}." if amount else ", бесплатно."),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="✅ Подтвердить", callback_data=f"p_xok_{r['id']}")],
                [InlineKeyboardButton(text="❌ Нет", callback_data=f"p_xno_{r['id']}")]]))
    except Exception:
        pass


@router.callback_query(F.data.startswith("p_xok_"))
async def extend_ok(call: CallbackQuery):
    r = await rent(int(call.data[len("p_xok_"):]))
    if not r or r["owner_id"] != call.from_user.id or r["status"] != ACTIVE \
            or not r["ext_hours"]:
        await call.answer("Продление уже не ждёт")
        return
    if r["ext_fee"] and await balance(r["owner_id"]) < r["ext_fee"]:
        await call.answer("На балансе не хватает на комиссию.", show_alert=True)
        return
    await _run(
        f"""UPDATE {S}.park_rents SET ends_at = ends_at + make_interval(hours => ext_hours),
                hours = hours + ext_hours, amount = amount + ext_amount,
                fee = fee + ext_fee, ext_hours=0, ext_amount=0, ext_fee=0,
                warned=FALSE
            WHERE id=$1""", r["id"])
    await charge(r["owner_id"], r["ext_fee"])
    await call.answer("Продлено")
    await call.message.edit_reply_markup(reply_markup=None)
    r = await rent(r["id"])
    await refresh_counter(r)
    try:
        await BOT["bot"].send_message(
            r["renter_id"], f"➕ Продлено до {(await to_local(r['ends_at'])):%H:%M}.")
    except Exception:
        pass


@router.callback_query(F.data.startswith("p_xno_"))
async def extend_no(call: CallbackQuery):
    r = await rent(int(call.data[len("p_xno_"):]))
    if not r or r["owner_id"] != call.from_user.id:
        await call.answer()
        return
    await _run(f"UPDATE {S}.park_rents SET ext_hours=0, ext_amount=0, ext_fee=0 "
               f"WHERE id=$1", r["id"])
    await call.answer("Отказано")
    await call.message.edit_reply_markup(reply_markup=None)
    try:
        await BOT["bot"].send_message(r["renter_id"], "Владелец не смог продлить место.")
    except Exception:
        pass


@router.callback_query(F.data.startswith("p_end_"))
async def finish_early(call: CallbackQuery):
    r = await rent(int(call.data[len("p_end_"):]))
    if not r or r["renter_id"] != call.from_user.id or r["status"] != ACTIVE:
        await call.answer("Аренда уже закончилась")
        return
    await _run(f"UPDATE {S}.park_rents SET status='done', ends_at=$2 WHERE id=$1",
               r["id"], utcnow())
    await call.answer("Спасибо! Место снова свободно")
    await call.message.edit_text("🏁 Вы уехали — место снова в списке свободных.")
    try:
        await BOT["bot"].send_message(r["owner_id"],
                                      "🏁 Арендатор уехал раньше — место снова свободно.")
    except Exception:
        pass


@router.callback_query(F.data == "p_rents")
async def my_rents(call: CallbackQuery):
    await call.answer()
    rows = await _all(f"""SELECT * FROM {S}.park_rents
                          WHERE (renter_id=$1 OR owner_id=$1) AND status IN ('wait','active')
                          ORDER BY id""", call.from_user.id)
    if not rows:
        await call.message.answer("Сейчас аренд нет.",
                                  reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                                      InlineKeyboardButton(text="⇦", callback_data="p_home")]]))
        return
    for r in rows:
        sp = await spot(r["spot_id"])
        if r["status"] == WAIT:
            await call.message.answer(f"📨 Заявка на {spot_line(sp)} ждёт ответа владельца.")
        elif r["renter_id"] == call.from_user.id:
            await call.message.answer(await counter_text(r, sp), reply_markup=counter_kb(r["id"]))
        else:
            renter = await person(r["renter_id"])
            ends = await to_local(r["ends_at"])
            await call.message.answer(f"🅿️ {spot_line(sp)} сдано до {ends:%H:%M}.\n"
                                      f"Арендатор: {contact_line(renter)}")


# =====================================================================
# ВЛАДЕЛЕЦ: НОВОЕ МЕСТО
# =====================================================================

class NewSpot(StatesGroup):
    place = State()
    floor = State()
    landmark = State()
    schedule = State()
    price = State()
    phone = State()


SCHEDULE_KB = InlineKeyboardMarkup(inline_keyboard=[
    [InlineKeyboardButton(text="Круглосуточно, каждый день", callback_data="p_sch_1234567_0_24")],
    [InlineKeyboardButton(text="Будни 9:00–19:00", callback_data="p_sch_12345_9_19")],
    [InlineKeyboardButton(text="Каждую ночь 20:00–8:00", callback_data="p_sch_1234567_20_8")],
    [InlineKeyboardButton(text="Выходные целиком", callback_data="p_sch_67_0_24")]])


@router.callback_query(F.data == "p_new")
async def new_spot(call: CallbackQuery, state: FSMContext):
    await call.answer()
    await state.clear()
    if not await neighbour(call.message, call.from_user.id):
        return
    await state.set_state(NewSpot.place)
    await call.message.answer("🅿️ <b>Сдать место</b> — пять коротких вопросов.\n\n"
                              "1. Номер места, как он написан на полу или стене.")


@router.message(NewSpot.place, F.text)
async def new_place(message: Message, state: FSMContext):
    await state.update_data(place=message.text.strip()[:20])
    await state.set_state(NewSpot.floor)
    await message.answer("2. Этаж или уровень парковки: «−1», «2», «улица».")


@router.message(NewSpot.floor, F.text)
async def new_floor(message: Message, state: FSMContext):
    await state.update_data(floor=message.text.strip()[:20])
    await state.set_state(NewSpot.landmark)
    await message.answer("3. Ориентир, чтобы найти быстро: «у лифта», «за "
                         "колонной Б», «въезд с Лесной».")


@router.message(NewSpot.landmark, F.text)
async def new_landmark(message: Message, state: FSMContext):
    await state.update_data(landmark=message.text.strip()[:80])
    await state.set_state(NewSpot.schedule)
    await message.answer(
        "4. Когда место можно занимать? Выберите или напишите своё: "
        "«пн-пт 8-20», «сб-вс круглосуточно», «каждый день 22-7».",
        reply_markup=SCHEDULE_KB)


async def _schedule_chosen(target, state: FSMContext, days, a, b):
    await state.update_data(days=days, hour_from=a, hour_to=b)
    await state.set_state(NewSpot.price)
    await target.answer(
        f"✅ {schedule_label(days, a, b)}.\n\n"
        "5. Цена. Напишите так: «1 час бесплатно, дальше 1000» — или "
        "просто «300» за час, или «бесплатно».")


@router.callback_query(NewSpot.schedule, F.data.startswith("p_sch_"))
async def new_schedule_button(call: CallbackQuery, state: FSMContext):
    _, _, days, a, b = call.data.split("_")
    await call.answer()
    await _schedule_chosen(call.message, state, days, int(a), int(b))


@router.message(NewSpot.schedule, F.text)
async def new_schedule_text(message: Message, state: FSMContext):
    parsed = parse_schedule(message.text)
    if not parsed:
        await message.answer("Не поняла график. Пример: «пн-пт 9-19».",
                             reply_markup=SCHEDULE_KB)
        return
    await _schedule_chosen(message, state, *parsed)


def parse_tariff(text: str):
    """«1 час бесплатно, дальше 1000» → (1, 1000). «бесплатно» → (0, 0)."""
    low = (text or "").lower()
    numbers = [int(x) for x in re.findall(r"\d+", low.replace(" ", ""))]
    if "бесплат" in low and not numbers:
        return 0, 0
    if "бесплат" in low and len(numbers) >= 2:
        return min(numbers[0], 24), numbers[1]
    if "бесплат" in low and len(numbers) == 1:
        # «первый час бесплатно, дальше 1000» без цифры часа
        return 1, numbers[0]
    if len(numbers) == 1:
        return 0, numbers[0]
    return None


@router.message(NewSpot.price, F.text)
async def new_price(message: Message, state: FSMContext):
    parsed = parse_tariff(message.text)
    if not parsed or parsed[1] > 100_000:
        await message.answer("Не поняла цену. Пример: «1 час бесплатно, дальше 1000».")
        return
    await state.update_data(free_hours=parsed[0], price=parsed[1])
    me = await person(message.from_user.id)
    if me and me.get("phone"):
        await save_spot(message, state)
        return
    await state.set_state(NewSpot.phone)
    await message.answer("Последнее: ваш номер. На него соседи будут переводить "
                         "оплату по СБП.", reply_markup=PHONE_KB)


@router.message(NewSpot.phone, F.contact)
async def new_phone(message: Message, state: FSMContext):
    await save_person(message.from_user, message.contact.phone_number)
    await message.answer("Номер сохранён.", reply_markup=ReplyKeyboardRemove())
    await save_spot(message, state)


@router.message(NewSpot.phone)
async def new_phone_text(message: Message):
    await message.answer("Нажмите кнопку «📱 Отправить мой номер» внизу.",
                         reply_markup=PHONE_KB)


async def save_spot(message: Message, state: FSMContext):
    data = await state.get_data()
    await state.clear()
    await save_person(message.from_user)
    # Проверяем ещё раз: анкета длинная, за это время из чата могли уйти.
    # Владелице сервиса — только настоящее членство: сдавать место она
    # может лишь в своём доме, как все.
    found = await houses()
    mine = {cid: t for cid, t in found.items()
            if await is_member(cid, message.from_user.id)}
    if not mine:
        await message.answer(NOT_NEIGHBOUR)
        return
    house_id, house = next(iter(mine.items()))
    await _run(
        f"""INSERT INTO {S}.park_spots (owner_id, place, floor, landmark, days,
                hour_from, hour_to, free_hours, price, house_id)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)""",
        message.from_user.id, data["place"], data["floor"], data["landmark"],
        data["days"], data["hour_from"], data["hour_to"],
        data["free_hours"], data["price"], house_id)
    await announce(message.from_user, data, house_id)
    sp = {"place": data["place"], "floor": data["floor"], "landmark": data["landmark"],
          "free_hours": data["free_hours"], "price": data["price"]}
    pct = await percent()
    note = ""
    if data["price"] and pct:
        need = fee_for(price_for(data["free_hours"] + 1, data["free_hours"],
                                 data["price"]), pct)
        if await balance(message.from_user.id) < need:
            note = (f"\n\n⚠️ Чтобы место появилось в списке, пополните баланс: "
                    f"комиссия сервиса {pct}% с каждой сделки, на первый "
                    f"платный час нужно {rub(need)}. «💰 Баланс владельца».")
    await message.answer(
        f"✅ <b>Место {spot_line(sp)} сдаётся</b> — соседям из чата "
        f"«{html.escape(house)}».\n\n"
        f"{tariff_line(sp)}, {schedule_label(data['days'], data['hour_from'], data['hour_to'])}."
        f"\n\nО новом месте я написала в домовой чат — чтобы соседи "
        f"видели, кто сдаёт.{note}", reply_markup=home_kb())


async def announce(user, data: dict, house_id: int):
    """Новое место — в домовой чат, с именем владельца.

    Это вторая защита после проверки членства: в большом чате
    состоят и случайные люди. Сосед, которого никто не знает, виден
    всем сразу, и администратор чата успеет его убрать.
    """
    name = html.escape(user.full_name or "Сосед")
    if user.username:
        name += f" (@{html.escape(user.username)})"
    sp = {"place": data["place"], "floor": data["floor"],
          "landmark": data["landmark"], "free_hours": data["free_hours"],
          "price": data["price"]}
    link = f"https://t.me/{BOT['username']}?start=go" if BOT["username"] else ""
    try:
        await BOT["bot"].send_message(
            house_id,
            f"🅿️ <b>{name}</b> сдаёт место {spot_line(sp)}\n"
            f"{tariff_line(sp)}, "
            f"{schedule_label(data['days'], data['hour_from'], data['hour_to'])}.\n\n"
            f"<i>Не знаете этого соседа — напишите администратору чата.</i>",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Открыть парковку", url=link)]]) if link else None)
    except Exception as e:
        logging.info(f"Парковка: объявление в чат {house_id} не ушло: {e}")


# =====================================================================
# ВЛАДЕЛЕЦ: МОИ МЕСТА И БАЛАНС
# =====================================================================

@router.callback_query(F.data == "p_mine")
async def my_spots(call: CallbackQuery):
    await call.answer()
    spots = await _all(f"SELECT * FROM {S}.park_spots WHERE owner_id=$1 ORDER BY id",
                       call.from_user.id)
    if not spots:
        await call.message.answer("У вас нет мест. «🅿️ Сдать своё место» — на главном.",
                                  reply_markup=home_kb())
        return
    busy = await busy_spots()
    for sp in spots:
        state = ("⏸ на паузе" if not sp["active"] else
                 "🚗 занято" if sp["id"] in busy else "🟢 сдаётся")
        toggle = ("▶️ Включить" if not sp["active"] else "⏸ Пауза")
        await call.message.answer(
            f"🅿️ <b>{spot_line(sp)}</b> — {state}\n"
            f"🏠 {html.escape((await houses()).get(sp.get('house_id'), 'дом не подключён'))}\n"
            f"{tariff_line(sp)}, {schedule_label(sp['days'], sp['hour_from'], sp['hour_to'])}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=toggle, callback_data=f"p_t_{sp['id']}"),
                InlineKeyboardButton(text="🗑 Удалить", callback_data=f"p_d_{sp['id']}")]]))


@router.callback_query(F.data.startswith("p_t_"))
async def toggle_spot(call: CallbackQuery):
    sp = await spot(int(call.data[len("p_t_"):]))
    if not sp or sp["owner_id"] != call.from_user.id:
        await call.answer()
        return
    await _run(f"UPDATE {S}.park_spots SET active = NOT active WHERE id=$1", sp["id"])
    await call.answer("Место на паузе" if sp["active"] else "Место снова сдаётся")
    await call.message.edit_reply_markup(reply_markup=None)


@router.callback_query(F.data.startswith("p_d_"))
async def delete_spot(call: CallbackQuery):
    sp = await spot(int(call.data[len("p_d_"):]))
    if not sp or sp["owner_id"] != call.from_user.id:
        await call.answer()
        return
    if sp["id"] in await busy_spots():
        await call.answer("Сейчас место арендовано — удалить можно после.", show_alert=True)
        return
    await _run(f"DELETE FROM {S}.park_spots WHERE id=$1", sp["id"])
    await call.answer("Удалено")
    await call.message.edit_text("🗑 Место удалено.")


class TopUp(StatesGroup):
    amount = State()


@router.callback_query(F.data == "p_wallet")
async def wallet(call: CallbackQuery):
    await call.answer()
    pct = await percent()
    hint = await database.get_setting(PAY_KEY) or ""
    text = (f"💰 <b>Баланс владельца: {rub(await balance(call.from_user.id))}</b>\n\n"
            f"Сервис берёт {pct}% с каждой подтверждённой платной аренды — "
            f"списывается с этого баланса. Бесплатные аренды без комиссии.")
    rows = []
    if hint:
        text += f"\n\n<b>Как пополнить:</b>\n{html.escape(hint)}"
        rows.append([InlineKeyboardButton(text="📨 Я перевёл", callback_data="p_top")])
    else:
        text += "\n\nПополнение пока не настроено — напишите администратору."
    rows.append([InlineKeyboardButton(text="⇦", callback_data="p_home")])
    await call.message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data == "p_top")
async def topup_ask(call: CallbackQuery, state: FSMContext):
    await call.answer()
    await state.set_state(TopUp.amount)
    await call.message.answer("Сколько перевели? Числом, в рублях.")


@router.message(TopUp.amount, F.text)
async def topup_amount(message: Message, state: FSMContext):
    digits = re.sub(r"\D", "", message.text or "")
    amount = int(digits) if digits else 0
    if not 0 < amount <= 100_000:
        await message.answer("Нужна сумма числом, например 500.")
        return
    await state.clear()
    row = await _one(f"INSERT INTO {S}.park_topups (owner_id, amount) VALUES ($1, $2) "
                     f"RETURNING id", message.from_user.id, amount)
    await message.answer("📨 Отправила на проверку. Баланс пополнится, когда "
                         "администратор увидит перевод.")
    who = await person(message.from_user.id)
    if config.ADMIN_ID:
        try:
            await BOT["bot"].send_message(
                config.ADMIN_ID,
                f"💰 Пополнение баланса парковки: {rub(amount)}\nОт: {contact_line(who)}",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="✅ Пришло", callback_data=f"p_ta_{row['id']}"),
                    InlineKeyboardButton(text="❌ Нет", callback_data=f"p_tn_{row['id']}")]]))
        except Exception as e:
            logging.warning(f"Парковка: администратор не получил пополнение: {e}")


@router.callback_query(F.data.startswith("p_ta_") | F.data.startswith("p_tn_"))
async def topup_decide(call: CallbackQuery):
    if not config.is_admin(call.from_user.id):
        await call.answer()
        return
    ok = call.data.startswith("p_ta_")
    top_id = int(call.data[5:])
    row = await _one(f"UPDATE {S}.park_topups SET status=$2 WHERE id=$1 AND status='wait' "
                     f"RETURNING owner_id, amount", top_id, "ok" if ok else "no")
    if not row:
        await call.answer("Уже решено")
        return
    if ok:
        await _run(f"""INSERT INTO {S}.park_wallet (owner_id, balance) VALUES ($1, $2)
                       ON CONFLICT (owner_id) DO UPDATE
                       SET balance = {S}.park_wallet.balance + $2""",
                   row["owner_id"], row["amount"])
    await call.answer("Готово")
    await call.message.edit_reply_markup(reply_markup=None)
    try:
        await BOT["bot"].send_message(
            row["owner_id"],
            f"💰 Баланс пополнен на {rub(row['amount'])}. Сейчас: "
            f"{rub(await balance(row['owner_id']))}." if ok else
            "Пополнение не подтвердилось — перевод не найден. Напишите администратору.")
    except Exception:
        pass


# =====================================================================
# АДМИНИСТРАТОР
# =====================================================================

@router.message(F.chat.type == "private", F.text.regexp(r"^/(админ|admin)\b"))
async def admin(message: Message):
    if not config.is_admin(message.from_user.id):
        return
    parts = message.text.split(maxsplit=2)
    if len(parts) >= 3 and parts[1] in ("процент", "fee"):
        digits = re.sub(r"\D", "", parts[2])
        if digits and 0 <= int(digits) <= 50:
            await database.set_setting(FEE_KEY, digits)
            await message.answer(f"✅ Комиссия: {digits}%")
            return
    if len(parts) >= 3 and parts[1] in ("пополнение", "pay"):
        await database.set_setting(PAY_KEY, parts[2].strip()[:400])
        await message.answer("✅ Владельцы увидят это в «Балансе».")
        return
    earned = await _one(f"SELECT earned FROM {S}.park_wallet WHERE owner_id=0")
    stats = await _one(f"""SELECT COUNT(*) FILTER (WHERE status IN ('active','done')) AS deals,
                                  COALESCE(SUM(fee) FILTER (WHERE status IN ('active','done')), 0) AS fees
                           FROM {S}.park_rents""")
    spots = await _one(f"SELECT COUNT(*) AS n FROM {S}.park_spots WHERE active")
    waiting = await _one(f"SELECT COUNT(*) AS n FROM {S}.park_topups WHERE status='wait'")
    hint = await database.get_setting(PAY_KEY) or "не задано"
    await message.answer(
        f"🛠 <b>Парковка</b>\n\n"
        f"Мест сдаётся: {spots['n']}\nСделок: {stats['deals']}\n"
        f"Комиссия заработана: {rub(stats['fees'])}\n"
        f"Пополнений ждут проверки: {waiting['n']}\n\n"
        f"Процент: {await percent()}%\nКак пополнять: {html.escape(hint)}\n\n"
        f"<code>/админ процент 10</code>\n"
        f"<code>/админ пополнение СБП +7… Т-банк, Имя</code>")


# =====================================================================
# ФОН: ЗАЯВКИ, ОТСЧЁТ, КОНЕЦ
# =====================================================================

async def refresh_counter(r: dict):
    if not r.get("counter_msg"):
        return
    sp = await spot(r["spot_id"])
    try:
        await BOT["bot"].edit_message_text(
            await counter_text(r, sp), chat_id=r["renter_id"],
            message_id=r["counter_msg"], reply_markup=counter_kb(r["id"]))
    except Exception:
        pass        # текст не изменился или сообщение удалено — не беда


async def tick(bot: Bot, update_counters: bool):
    now = utcnow()
    # Заявки, на которые владелец не ответил
    for r in await _all(f"""UPDATE {S}.park_rents SET status='gone'
                            WHERE status='wait' AND created_at < $1
                            RETURNING *""", now - timedelta(minutes=HOLD_MINUTES)):
        for who, text in ((r["renter_id"], "⌛ Владелец не ответил за "
                           f"{HOLD_MINUTES} минут — заявка снята. Если перевели "
                           f"деньги, свяжитесь с ним напрямую."),
                          (r["owner_id"], "⌛ Заявка на ваше место снята: вы не "
                           "ответили вовремя.")):
            try:
                await bot.send_message(who, text)
            except Exception:
                pass

    # Скоро конец
    for r in await _all(f"""UPDATE {S}.park_rents SET warned=TRUE
                            WHERE status='active' AND NOT warned AND ends_at < $1
                            RETURNING *""", now + timedelta(minutes=WARN_MINUTES)):
        try:
            await bot.send_message(r["renter_id"],
                                   f"⏰ Через {WARN_MINUTES} минут время на парковке "
                                   f"заканчивается. Продлить — кнопкой в отсчёте.")
        except Exception:
            pass

    # Время вышло
    for r in await _all(f"""UPDATE {S}.park_rents SET status='done'
                            WHERE status='active' AND ends_at <= $1
                            RETURNING *""", now):
        sp = await spot(r["spot_id"])
        for who, text in ((r["renter_id"], "🏁 Оплаченное время вышло. Спасибо!"),
                          (r["owner_id"], f"🏁 Аренда места {spot_line(sp)} "
                                          f"закончилась — оно снова в списке.")):
            try:
                await bot.send_message(who, text)
            except Exception:
                pass
        if r.get("counter_msg"):
            try:
                await bot.edit_message_text("🏁 Время вышло.", chat_id=r["renter_id"],
                                            message_id=r["counter_msg"])
            except Exception:
                pass

    if update_counters:
        for r in await _all(f"SELECT * FROM {S}.park_rents WHERE status='active' "
                            f"AND counter_msg IS NOT NULL"):
            await refresh_counter(r)


async def scheduler(bot: Bot):
    await asyncio.sleep(60)
    ticks = 0
    while True:
        try:
            await tick(bot, update_counters=ticks % 5 == 0)
        except Exception as e:
            logging.warning(f"Парковка: фоновая проверка упала: {e}")
        ticks += 1
        await asyncio.sleep(60)
