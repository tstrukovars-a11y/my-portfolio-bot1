# parking.py — аренда машино-места между соседями. Свой бот.
#
# У одного место стоит пустым с девяти до семи, пока он на работе. У
# другого гости, и машину ставить некуда. Оба живут в одном доме и
# сидят в одном чате — но договориться там неудобно: сообщение тонет,
# непонятно, свободно ли сейчас, сколько стоит и кому переводить.
#
# Бот — витрина мест с поиском. Человек выбирает день, время заезда и
# сколько часов нужно, — и видит только те места, что свободны в это
# окно по графику владельца и без чужих броней, от дешёвых к дорогим, с
# фильтром по цене за час. Бронировать можно наперёд. Дальше всё идёт
# между двумя людьми: заявка, перевод, подтверждение, отсчёт, а если
# машина не уехала вовремя — кнопка «заберите машину» у владельца. В
# домовой чат бот не пишет ничего, кроме ответа на прямую команду.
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
# своего дома; ушёл из чата — его места пропадают из списка.
#
# Комиссия сервиса берётся с владельца места, а не с перевода. Владелец
# заранее пополняет баланс, и при каждой подтверждённой сделке с него
# списывается процент. Не хватает на сделку — такого варианта времени
# арендатор просто не увидит: обещать место, которое владелец не сможет
# подтвердить, хуже, чем не показывать его.
import asyncio
import html
import json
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
# Тестовый дом — чтобы проверить сервис без настоящего домового чата.
# Номер положительный: у настоящих групп он всегда отрицательный, так что
# спутать нельзя. «Соседи» тестового дома — список в настройке: владелица
# и те, кто пришёл по её ссылке-приглашению. В нём можно снять и своё
# место — иначе одной не проверить ни заявку, ни «заберите машину».
TEST_HOUSE = 1
TEST_TITLE = "🧪 Тестовый дом"
TEST_MEMBERS_KEY = "park_test_members"
TEST_CODE_KEY = "park_test_code"
FEE_DEFAULT = 10
HOLD_MINUTES = 20                  # сколько заявка ждёт ответа владельца
WARN_MINUTES = 15                  # за сколько до конца напомнить
HOUR_CHOICES = (1, 2, 3, 4, 6, 8, 12, 24, 48, 72, 168)
DAYS_AHEAD = 21                    # на сколько дней вперёд можно бронировать
PRICE_CAPS = (0, 1, 300, 500, 1000)  # 0 — любая цена, 1 — только бесплатные
KICK_EVERY = 10                    # не чаще раза в 10 минут «заберите машину»
KICK_WINDOW_HOURS = 48             # сколько после конца аренды можно просить

WAIT, BOOKED, ACTIVE, DONE, GONE = "wait", "booked", "active", "done", "gone"
HOLDING = (WAIT, BOOKED, ACTIVE)   # эти занимают место на своё время

DAY_NAMES = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


def attach(bot: Bot, username: str):
    BOT["bot"], BOT["username"] = bot, username or ""


def rub(n) -> str:
    return f"{int(n or 0):,}".replace(",", " ") + " ₽"


# =====================================================================
# ЧИСТЫЕ ВЫЧИСЛЕНИЯ — без базы, проверяются тестами
# =====================================================================

def price_for(hours: int, free_hours: int, price: int, day_price: int = 0) -> int:
    """Сколько стоит окно в hours часов.

    «Час бесплатно, дальше по 1000» — бесплатные часы вычитаются из
    начала, остальные оплачиваются целиком. Есть цена за сутки — полные
    сутки идут по ней, а хвост по часам, но не дороже ещё одних суток.
    Только суточная цена — каждые начатые сутки.
    """
    hours, free = int(hours), int(free_hours or 0)
    price, day_price = int(price or 0), int(day_price or 0)
    if not day_price:
        return max(0, hours - free) * price
    if hours <= free:
        return 0
    days, rest = divmod(hours, 24)
    if not price:
        return (days + (1 if rest else 0)) * day_price
    rest_cost = max(0, rest - (free if not days else 0)) * price
    return days * day_price + min(rest_cost, day_price)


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


# График места — список правил. Правило: дни недели, часы и, если
# задано, даты «с — по». {"d": "12345", "f": 9, "t": 18, "a": "2026-12-01",
# "b": "2026-12-31"}. Ночное правило (t <= f) относится к дню, в который
# началось: «пт 22-7» открыто с пятницы вечером до субботнего утра.

MONTHS = ("январ", "феврал", "март", "апрел", "ма", "июн", "июл", "август",
          "сентябр", "октябр", "ноябр", "декабр")
MONTH_NAMES = ("январь", "февраль", "март", "апрель", "май", "июнь", "июль",
               "август", "сентябрь", "октябрь", "ноябрь", "декабрь")
_MONTH_RE = r"(январ\w*|феврал\w*|март\w*|апрел\w*|ма[йяе]\w*|июн\w*|июл\w*|август\w*|сентябр\w*|октябр\w*|ноябр\w*|декабр\w*)"


def _month_no(word: str) -> int:
    for n, stem in enumerate(MONTHS, start=1):
        if word.startswith(stem):
            return n
    return 0


def _date(day: int, month: int, today, year: int = None):
    """День и месяц → дата: ближайшая, не раньше сегодняшнего дня."""
    from datetime import date
    try:
        found = date(year or today.year, month, day)
        if year is None and found < today:
            found = date(today.year + 1, month, day)
        return found
    except ValueError:
        return None


def parse_rule(text: str, today):
    """Одно правило из фразы — или None.

    «с 29 декабря по 7 января», «1 января с 12 до 17», «декабрь будни
    с 9 до 18», «декабрь выходные», «пн-пт 8-20», «каждый день 22-7».
    """
    import calendar
    from datetime import timedelta as td
    low = (text or "").lower().replace("—", "-").replace("–", "-").replace("ё", "е")
    low = re.sub(r"\bс\s+(\d{1,2})(?::\d{2})?\s+до\w*\s+(\d{1,2})(?::\d{2})?", r"\1-\2", low)
    low = re.sub(r"\bс\s+(\d{1,2}(?::\d{2})?)\s*-\s*", r"\1-", low)

    # Даты: «29 декабря», «29.12», «29.12.2026»
    token = re.compile(r"(\d{1,2})(?:\s*\.\s*(\d{1,2})(?:\s*\.\s*(\d{2,4}))?|\s+" + _MONTH_RE + r")")
    dates = []
    for m in token.finditer(low):
        day = int(m.group(1))
        month = int(m.group(2)) if m.group(2) else _month_no(m.group(4))
        year = int(m.group(3)) if m.group(3) else None
        if year and year < 100:
            year += 2000
        if month:
            dates.append((day, month, year, m.span()))
    rest = low
    for *_, (a, b) in reversed(dates):
        rest = rest[:a] + " " + rest[b:]
    first = last = None
    if dates:
        d1, m1, y1, _ = dates[0]
        first = _date(d1, m1, today, y1)
        if len(dates) > 1:
            d2, m2, y2, _ = dates[1]
            last = _date(d2, m2, first or today, y2)
            if last and first and last < first:
                last = _date(d2, m2, first, (y2 or first.year) + 1)
        else:
            last = first
        if not first or not last:
            return None
    else:
        month = re.search(r"\b" + _MONTH_RE, rest)
        if month:
            n = _month_no(month.group(1))
            year = today.year if n >= today.month else today.year + 1
            from datetime import date
            first = date(year, n, 1)
            last = date(year, n, calendar.monthrange(year, n)[1])
            rest = rest[:month.start()] + " " + rest[month.end():]

    days = ""
    if "будн" in rest:
        days = "12345"
    elif "выходн" in rest:
        days = "67"
    else:
        span = re.search(r"\b(пн|вт|ср|чт|пт|сб|вс)\s*-\s*(пн|вт|ср|чт|пт|сб|вс)\b", rest)
        if span:
            a, b = DAY_WORDS[span.group(1)], DAY_WORDS[span.group(2)]
            days = "".join(str(d) for d in range(a, b + 1)) if a <= b else \
                "".join(str(d) for d in list(range(a, 8)) + list(range(1, b + 1)))
            rest = rest[:span.start()] + " " + rest[span.end():]
        else:
            found = [DAY_WORDS[w] for w in re.findall(r"\b(пн|вт|ср|чт|пт|сб|вс)\b", rest)]
            days = "".join(str(d) for d in sorted(set(found)))
    named_days = bool(days) or "кажд" in rest or "ежедн" in rest or "все дни" in rest
    days = days or "1234567"

    hours = re.search(r"(\d{1,2})(?::\d{2})?\s*-\s*(\d{1,2})(?::\d{2})?", rest)
    if hours:
        f, t = int(hours.group(1)), int(hours.group(2))
        if not (0 <= f <= 24 and 0 <= t <= 24) or f == t:
            return None
    elif "круглосуточ" in rest or first or named_days:
        f, t = 0, 24
    else:
        return None
    if f == 24:
        f = 0
    rule = {"d": days, "f": f, "t": t}
    if first:
        rule["a"], rule["b"] = first.isoformat(), last.isoformat()
    return rule


def parse_schedule(text: str, today=None):
    """Весь график: правила через «;» или с новой строки. None — не понял."""
    from datetime import date
    today = today or date.today()
    rules = []
    for part in re.split(r"[;\n]+", text or ""):
        if not part.strip():
            continue
        rule = parse_rule(part, today)
        if not rule:
            return None
        rules.append(rule)
    return rules or None


def spot_rules(sp: dict) -> list:
    """Правила места. У старых мест — одно, из дней и часов."""
    raw = sp.get("rules")
    if raw:
        try:
            found = json.loads(raw) if isinstance(raw, str) else raw
            if found:
                return found
        except (ValueError, TypeError):
            pass
    return [{"d": sp.get("days") or "1234567", "f": sp.get("hour_from") or 0,
             "t": 24 if sp.get("hour_to") is None else sp["hour_to"]}]


def rule_open(rule: dict, moment: datetime) -> bool:
    from datetime import timedelta as td
    f, t = int(rule.get("f", 0)), int(rule.get("t", 24))
    hour = moment.hour
    if f < t:
        if not f <= hour < t:
            return False
        day = moment.date()
    else:                                      # ночь: 22-7
        if hour >= f:
            day = moment.date()
        elif hour < t:
            day = moment.date() - td(days=1)
        else:
            return False
    if str(day.isoweekday()) not in (rule.get("d") or "1234567"):
        return False
    if rule.get("a") and day.isoformat() < rule["a"]:
        return False
    if rule.get("b") and day.isoformat() > rule["b"]:
        return False
    return True


def is_open(rules: list, moment: datetime) -> bool:
    return any(rule_open(r, moment) for r in rules)


def covered(rules: list, start: datetime, end: datetime) -> bool:
    """Открыто ли место всё окно. Границы правил — целые часы, поэтому
    достаточно проверить начало и каждый целый час внутри окна."""
    if not is_open(rules, start):
        return False
    moment = start.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    while moment < end:
        if not is_open(rules, moment):
            return False
        moment += timedelta(hours=1)
    return True


def _dates_label(rule: dict) -> str:
    import calendar
    from datetime import date
    if not rule.get("a"):
        return ""
    a, b = date.fromisoformat(rule["a"]), date.fromisoformat(rule["b"])
    if a.day == 1 and a.month == b.month and a.year == b.year and \
            b.day == calendar.monthrange(b.year, b.month)[1]:
        return MONTH_NAMES[a.month - 1]
    if a == b:
        return f"{a:%d.%m}"
    return f"{a:%d.%m}–{b:%d.%m}"


def rule_label(rule: dict) -> str:
    dates = _dates_label(rule)
    week = schedule_label(rule.get("d"), rule.get("f", 0), rule.get("t", 24))
    if dates and week.startswith("каждый день, "):
        week = week[len("каждый день, "):]
    # Без дат правило действует всегда — так и пишем, иначе «каждый день,
    # круглосуточно» непонятно: с какого и по какое?
    return f"{dates}, {week}" if dates else f"всегда, {week} (без конечной даты)"


def rules_label(rules: list) -> str:
    return "; ".join(rule_label(r) for r in rules)


def overlaps(a_start: datetime, a_end: datetime,
             b_start: datetime, b_end: datetime) -> bool:
    return a_start < b_end and b_start < a_end


def offer(spot: dict, start: datetime, hours: int, taken: list,
          balance: int, percent: int):
    """(к оплате, комиссия), если место можно взять на это окно, иначе None.

    Три границы: график владельца должен покрывать окно целиком, окно не
    должно задевать чужие заявки и брони (taken — их начала и концы), а
    комиссию за сделку владелец должен покрыть балансом: иначе он не
    сможет подтвердить, и человек зря прождёт.
    """
    end = start + timedelta(hours=hours)
    if not covered(spot_rules(spot), start, end):
        return None
    if any(overlaps(start, end, a, b) for a, b in taken):
        return None
    amount = price_for(hours, spot["free_hours"], spot["price"], spot.get("day_price"))
    fee = fee_for(amount, percent)
    if fee > balance:
        return None
    return amount, fee


def under_cap(amount: int, hours: int, cap: int) -> bool:
    """Фильтр «в среднем за час»: 0 — любая, 1 — только бесплатно.

    Считаем по сумме за выбранное окно: у места с суточной ценой час
    дешевле, чем у почасового, и сравнивать нужно то, что человек заплатит.
    """
    if cap == 0:
        return True
    if cap == 1:
        return amount == 0
    return amount <= cap * hours


def duration_label(hours: int) -> str:
    if hours == 168:
        return "неделя"
    if hours >= 24 and hours % 24 == 0:
        return f"{hours // 24} сут"
    return f"{hours} ч"


def window_label(start: datetime, hours: int) -> str:
    end = start + timedelta(hours=hours)
    clock = f"{end:%H:%M}"
    if clock == "00:00":
        # Конец суток пишем «24:00» того же дня, а не «00:00» следующего:
        # «по 2 января включительно» читается как «сб 02.01 24:00».
        end, clock = end - timedelta(days=1), "24:00"
    day = f"{DAY_NAMES[start.weekday()]} {start:%d.%m}"
    tail = clock if end.date() == start.date() else \
        f"{DAY_NAMES[end.weekday()]} {end:%d.%m} {clock}"
    return f"{day}, {start:%H:%M}–{tail}"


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
        for column in ("house_id BIGINT", "rules TEXT", "day_price INT DEFAULT 0"):
            await conn.execute(f"ALTER TABLE {S}.park_spots "
                               f"ADD COLUMN IF NOT EXISTS {column}")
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
        for column in ("left_at TIMESTAMP", "kicked_at TIMESTAMP"):
            await conn.execute(f"ALTER TABLE {S}.park_rents "
                               f"ADD COLUMN IF NOT EXISTS {column}")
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


async def percent_for(owner_id: int) -> int:
    """Комиссия с места этого владельца. С мест владелицы сервиса — ноль:
    брать с себя процент и пополнять себе же баланс бессмысленно."""
    return 0 if config.is_admin(owner_id) else await percent()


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
    try:
        raw = json.loads(await database.get_setting(HOUSES_KEY) or "{}")
        return {int(k): v for k, v in raw.items()}
    except (ValueError, TypeError):
        return {}


async def save_houses(found: dict):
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
    if chat_id == TEST_HOUSE:
        return user_id in await test_members()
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


async def test_members() -> set:
    try:
        return set(json.loads(await database.get_setting(TEST_MEMBERS_KEY) or "[]"))
    except (ValueError, TypeError):
        return set()


async def add_test_member(user_id: int):
    found = await test_members() | {user_id}
    await database.set_setting(TEST_MEMBERS_KEY, json.dumps(sorted(found)))


async def houses_of(user_id: int) -> dict:
    """Дома человека: {номер чата: название}. Владелица видит все."""
    found = await houses()
    if config.is_admin(user_id):
        return found
    return {cid: title for cid, title in found.items()
            if await is_member(cid, user_id)}


NOT_NEIGHBOUR = ("🏠 Парковка — только для соседей.\n\n"
                 "Бот не нашёл вас ни в одном подключённом домовом чате. "
                 "Если ваш дом уже подключён — вступите в его чат и нажмите "
                 "/start снова.\n\n"
                 "Если нет — подключите свой дом: кнопка ниже.")
NO_HOUSES = ("🏠 Парковка ещё не подключена ни к одному домовому чату.\n\n"
             "Подключите свой дом — кнопка ниже.")
HOW_TO_CONNECT = (
    "🏠 <b>Как подключить свой дом</b>\n\n"
    "1. Нажмите «Добавить бота в чат дома» и выберите чат.\n"
    "2. Если вы администратор чата — запрос уйдёт сам. Если нет — "
    "попросите администратора написать в чате <code>/house</code>.\n"
    "3. Владелица сервиса проверит и подтвердит — бот напишет об этом в "
    "чат.\n\n"
    "Боту в чате права администратора не нужны, и сам он туда ничего не "
    "пишет — только отвечает на /start.")


def connect_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="🏠 Подключить мой дом", callback_data="p_connect")]])


async def neighbour(target, user_id: int):
    """Дома человека — или отказ на экране и None."""
    if not await houses():
        await target.answer(NO_HOUSES, reply_markup=connect_kb())
        return None
    mine = await houses_of(user_id)
    if not mine:
        await target.answer(NOT_NEIGHBOUR, reply_markup=connect_kb())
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
    """Места, где прямо сейчас стоит машина или ждёт ответа заявка."""
    now = utcnow()
    rows = await _all(f"""SELECT spot_id FROM {S}.park_rents
                          WHERE status='wait'
                             OR (status IN ('booked','active')
                                 AND starts_at <= $1 AND ends_at > $1)""", now)
    return {r["spot_id"] for r in rows}


async def taken_of(spot_ids) -> dict:
    """{место: [(начало, конец) по местному времени]} — заявки и брони."""
    tz = timedelta(hours=await tz_hours())
    rows = await _all(f"""SELECT spot_id, starts_at, ends_at FROM {S}.park_rents
                          WHERE status IN ('wait','booked','active')
                            AND starts_at IS NOT NULL AND ends_at > $1""", utcnow())
    out = {}
    for r in rows:
        if r["spot_id"] in spot_ids:
            out.setdefault(r["spot_id"], []).append(
                (r["starts_at"] + tz, r["ends_at"] + tz))
    return out


async def search(viewer: int, house_ids, start: datetime, hours: int,
                 cap: int = 0) -> list:
    """[(место, к оплате, комиссия)] на окно — от дешёвых к дорогим.

    Только в домах смотрящего и только у тех владельцев, кто всё ещё
    в чате дома: ушёл из чата — место пропало.
    """
    spots = [sp for sp in await _all(f"SELECT * FROM {S}.park_spots WHERE active ORDER BY id")
             if (sp["owner_id"] != viewer or sp.get("house_id") == TEST_HOUSE)
             and sp.get("house_id") in house_ids]
    taken = await taken_of({sp["id"] for sp in spots})
    out = []
    for sp in spots:
        if not await is_member(sp["house_id"], sp["owner_id"]):
            continue
        got = offer(sp, start, hours, taken.get(sp["id"], []),
                    await balance(sp["owner_id"]), await percent_for(sp["owner_id"]))
        if got and under_cap(got[0], hours, cap):
            out.append((sp, *got))
    out.sort(key=lambda x: (x[1], x[0]["id"]))
    return out


async def own_notes(viewer: int, house_ids, start: datetime, hours: int) -> list:
    """Строки о своих местах на это окно: видят ли их соседи и почему нет.

    Себе своё место не сдашь, но владельцу нужно видеть, что оно в
    поиске есть, — иначе «мест нет» читается как «место не сохранилось».
    """
    pct = await percent_for(viewer)
    spots = [sp for sp in await _all(f"SELECT * FROM {S}.park_spots WHERE active ORDER BY id")
             if sp["owner_id"] == viewer and sp.get("house_id") in house_ids
             and sp.get("house_id") != TEST_HOUSE]
    if not spots:
        return []
    taken = await taken_of({sp["id"] for sp in spots})
    have = await balance(viewer)
    out = []
    for sp in spots:
        end = start + timedelta(hours=hours)
        name = f"Ваше место № {html.escape(str(sp['place']))}"
        if not covered(spot_rules(sp), start, end):
            out.append(f"{name}: по вашему графику в это время не сдаётся "
                       f"({rules_label(spot_rules(sp))}).")
            continue
        if any(overlaps(start, end, a, b) for a, b in taken.get(sp["id"], [])):
            out.append(f"{name}: на это время уже есть заявка или бронь.")
            continue
        amount = price_for(hours, sp["free_hours"], sp["price"], sp.get("day_price"))
        fee = fee_for(amount, pct)
        if fee > have:
            out.append(f"{name}: соседи его <b>не видят</b> — комиссия сервиса "
                       f"{rub(fee)}, а на балансе {rub(have)}. Пополните "
                       f"«💰 Баланс владельца».")
        else:
            out.append(f"{name}: соседи видят его за "
                       f"{'бесплатно' if not amount else rub(amount)}.")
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
    price, day = sp.get("price") or 0, sp.get("day_price") or 0
    if not price and not day:
        return "бесплатно"
    parts = []
    if price:
        parts.append(f"{rub(price)}/ч")
    if day:
        parts.append(f"{rub(day)}/сутки")
    line = ", ".join(parts)
    if sp.get("free_hours"):
        line = f"{sp['free_hours']} ч бесплатно, дальше {line}"
    return line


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
        "Найдите место на нужный день и время — с фильтром по цене — или "
        "сдайте своё, пока оно пустует.\n\n"
        "Всё — между вами и соседом: заявка, перевод напрямую владельцу, "
        "его подтверждение.")


@router.message(F.chat.type.in_({"group", "supergroup"}),
                F.text.regexp(r"^/(start|парковка|parking)(@\w+)?(\s|$)"))
async def in_group(message: Message):
    """В домовом чате — одна кнопка, а не меню.

    Списки и заявки в общем чате превратили бы его в ленту объявлений,
    и бота выгнали бы оттуда через день. Всё остальное — в личке.
    """
    # Бота добавили кнопкой «Подключить мой дом»: Телеграм сам присылает
    # «/start house» — это та же просьба, что /house.
    if (message.text.split(maxsplit=1) + [""])[1].strip() == "house":
        await bind_house(message)
        return
    link = f"https://t.me/{BOT['username']}?start=go" if BOT["username"] else ""
    if not link:
        return
    if message.chat.id not in await houses():
        await message.answer("🏠 Этот чат ещё не подключён к парковке. "
                             "Администратор чата — напишите /дом.")
        return
    now = (await local_now()).replace(second=0, microsecond=0)
    count = len(await search(0, {message.chat.id}, now, 1))
    await message.answer(
        f"🚗 Свободно прямо сейчас: {count}. Найти место на любой день, "
        f"снять или сдать — в личке с ботом.",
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


@router.callback_query(F.data == "p_connect")
async def connect(call: CallbackQuery):
    await call.answer()
    add = f"https://t.me/{BOT['username'].lstrip('@')}?startgroup=house"
    await call.message.answer(HOW_TO_CONNECT, reply_markup=InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="➕ Добавить бота в чат дома", url=add)]]))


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
    payload = (message.text.split(maxsplit=1) + [""])[1].strip()
    if payload.startswith("test_"):
        code = await database.get_setting(TEST_CODE_KEY)
        if code and payload == f"test_{code}" and TEST_HOUSE in await houses():
            await add_test_member(message.from_user.id)
            await message.answer(f"🧪 Вы в «{TEST_TITLE}» — можно сдавать и снимать "
                                 f"места для проверки.")
        else:
            await message.answer("Эта тестовая ссылка больше не действует.")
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
# АРЕНДАТОР: ПОИСК
# =====================================================================
#
# Поиск — три шага кнопками: день, время заезда, сколько часов. Всё,
# что выбрано, едет в данных кнопки: «p_q_20261216_10_3_0» — день, час,
# часы, потолок цены. Так шаг назад и фильтр по цене не требуют помнить
# разговор, а старая кнопка ведёт ровно туда, куда вела.

NOW = "nw"           # «сейчас» вместо часа заезда


def _back(data: str) -> list:
    return [InlineKeyboardButton(text="⇦", callback_data=data)]


@router.callback_query(F.data == "p_find")
async def find(call: CallbackQuery):
    await call.answer()
    if not await neighbour(call.message, call.from_user.id):
        return
    today = (await local_now()).date()
    rows = [[InlineKeyboardButton(text="📆 Период: с … по …", callback_data="p_qp")]]
    rows += _calendar(today, today, "p_qd_")
    rows.append(_back("p_home"))
    await call.message.answer(
        "📅 <b>Когда нужно место?</b>\n\nОдин день — нажмите его. Несколько "
        "дней подряд, например на Новый год, — «📆 Период».",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


def _calendar(first, today, prefix: str, days: int = DAYS_AHEAD) -> list:
    label = lambda d: ("Сегодня" if d == today else
                       "Завтра" if d == today + timedelta(days=1)
                       else f"{DAY_NAMES[d.weekday()]} {d:%d.%m}")
    buttons = [InlineKeyboardButton(text=label(d), callback_data=f"{prefix}{d:%Y%m%d}")
               for d in (first + timedelta(days=i) for i in range(days))]
    head = 2 if first == today else 0
    return ([buttons[:head]] if head else []) + \
        [buttons[i:i + 3] for i in range(head, len(buttons), 3)]


@router.callback_query(F.data == "p_qp")
async def period_first(call: CallbackQuery):
    """Период: сначала первый день, потом последний."""
    await call.answer()
    today = (await local_now()).date()
    rows = _calendar(today, today, "p_qp1_") + [_back("p_find")]
    await call.message.answer("📆 <b>С какого дня?</b>",
                              reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.startswith("p_qp1_"))
async def period_last(call: CallbackQuery):
    await call.answer()
    code = call.data[len("p_qp1_"):]
    first = _day(code).date()
    today = (await local_now()).date()
    rows = _calendar(first, today, f"p_qp2_{code}_", days=14) + [_back("p_qp")]
    await call.message.answer(
        f"📆 С {DAY_NAMES[first.weekday()]} {first:%d.%m} — <b>по какой день "
        f"включительно?</b>", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


def period_window(first, last, now: datetime):
    """(день, час или «сейчас», часов) — с начала первого дня до конца
    последнего. Если первый день сегодня — с этой минуты."""
    end = datetime.combine(last, datetime.min.time()) + timedelta(days=1)
    if first <= now.date():
        start, h = now.replace(second=0, microsecond=0), NOW
    else:
        start, h = datetime.combine(first, datetime.min.time()), "00"
    hours = max(1, math.ceil((end - start).total_seconds() / 3600))
    return f"{first:%Y%m%d}", h, hours


@router.callback_query(F.data.startswith("p_qp2_"))
async def period_done(call: CallbackQuery):
    _, _, a, b = call.data.split("_")
    first, last = _day(a).date(), _day(b).date()
    if last < first:
        await call.answer("Последний день раньше первого", show_alert=True)
        return
    await call.answer()
    code, h, hours = period_window(first, last, await local_now())
    await show_results(call, code, h, hours, 0)


def _day(code: str):
    return datetime.strptime(code, "%Y%m%d")


@router.callback_query(F.data.startswith("p_qd_"))
async def pick_day(call: CallbackQuery):
    await call.answer()
    code = call.data[len("p_qd_"):]
    day = _day(code)
    now = await local_now()
    hours = range(24)
    buttons, top = [], []
    if day.date() == now.date():
        top = [[InlineKeyboardButton(text="⚡ Сейчас", callback_data=f"p_qh_{code}_{NOW}")]]
        hours = range(now.hour + 1, 24)
    elif day.date() < now.date():
        await call.message.answer("Этот день уже прошёл — выберите другой.")
        return
    buttons += [InlineKeyboardButton(text=f"{h:02d}:00", callback_data=f"p_qh_{code}_{h:02d}")
                for h in hours]
    rows = top + [buttons[i:i + 6] for i in range(0, len(buttons), 6)] + [_back("p_find")]
    await call.message.answer(
        f"🕐 <b>{DAY_NAMES[day.weekday()]} {day:%d.%m} — во сколько заехать?</b>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.startswith("p_qh_"))
async def pick_start(call: CallbackQuery):
    await call.answer()
    _, _, code, h = call.data.split("_")
    buttons = [InlineKeyboardButton(text=duration_label(n),
                                    callback_data=f"p_q_{code}_{h}_{n}_0")
               for n in HOUR_CHOICES]
    rows = [buttons[:4], buttons[4:7], buttons[7:], _back(f"p_qd_{code}")]
    await call.message.answer("⏳ <b>На сколько?</b>",
                              reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


async def window_start(code: str, h: str):
    """Начало окна по местному времени, или None, если оно уже прошло."""
    now = await local_now()
    if h == NOW:
        return now.replace(second=0, microsecond=0)
    start = _day(code).replace(hour=int(h))
    return start if start > now - timedelta(minutes=30) else None


CAP_LABEL = {0: "Любая", 1: "Бесплатно", 300: "до 300 ₽/ч",
             500: "до 500 ₽/ч", 1000: "до 1000 ₽/ч"}


@router.callback_query(F.data.startswith("p_q_"))
async def results(call: CallbackQuery):
    await call.answer()
    _, _, code, h, hours, cap = call.data.split("_")
    await show_results(call, code, h, int(hours), int(cap))


async def show_results(call: CallbackQuery, code: str, h: str, hours: int, cap: int):
    mine = await neighbour(call.message, call.from_user.id)
    if not mine:
        return
    start = await window_start(code, h)
    if not start:
        await call.message.answer("Это время уже прошло — выберите другое.",
                                  reply_markup=InlineKeyboardMarkup(
                                      inline_keyboard=[_back("p_find")]))
        return
    found = await search(call.from_user.id, set(mine), start, hours, cap)
    base = f"{code}_{h}_{hours}"
    rows = [[InlineKeyboardButton(
        text=(f"№ {sp['place']} · {sp['floor'] or '—'} эт. · "
              f"{'бесплатно' if not amount else rub(amount)}")[:64],
        callback_data=f"p_b_{sp['id']}_{base}")] for sp, amount, _ in found[:20]]
    caps = [InlineKeyboardButton(text=("✓ " if c == cap else "") + CAP_LABEL[c],
                                 callback_data=f"p_q_{base}_{c}") for c in PRICE_CAPS]
    rows += [caps[:3], caps[3:],
             [InlineKeyboardButton(text="✏️ Другое время", callback_data="p_find")]]
    head = f"🔎 <b>{window_label(start, hours)}</b>\n\n"
    if found:
        head += (f"Свободно: {len(found)}" + (f", показаны 20 самых дешёвых" if len(found) > 20 else "")
                 + ". Цена — за всё время. Фильтр по цене за час — ниже.")
    else:
        head += ("Свободных мест у соседей на это время нет. Попробуйте другое "
                 "время или снимите фильтр по цене.")
    notes = await own_notes(call.from_user.id, set(mine), start, hours)
    if notes:
        head += "\n\n" + "\n".join(f"👁 {n}" for n in notes)
    await call.message.answer(head, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.startswith("p_b_"))
async def spot_card(call: CallbackQuery):
    await call.answer()
    _, _, spot_id, code, h, hours = call.data.split("_")
    sp = await spot(int(spot_id))
    house = await house_of_spot(sp, call.from_user.id) if sp else ""
    if not house:
        await call.message.answer("Это место вам недоступно.")
        return
    start = await window_start(code, h)
    hours = int(hours)
    got = None
    if start:
        taken = (await taken_of({sp["id"]})).get(sp["id"], [])
        got = offer(sp, start, hours, taken, await balance(sp["owner_id"]),
                    await percent_for(sp["owner_id"]))
    if not got:
        await call.message.answer("Это место на это время уже недоступно.",
                                  reply_markup=InlineKeyboardMarkup(
                                      inline_keyboard=[_back(f"p_q_{code}_{h}_{hours}_0")]))
        return
    amount, _ = got
    await call.message.answer(
        f"🅿️ <b>{spot_line(sp)}</b>\n🏠 {html.escape(house)}\n\n"
        f"Когда: {window_label(start, hours)}\n"
        f"Тариф: {tariff_line(sp)}\n"
        f"График: {rules_label(spot_rules(sp))}\n"
        f"К оплате: <b>{'бесплатно' if not amount else rub(amount)}</b>\n\n"
        f"<i>Заявка уйдёт владельцу лично. Переводите ему, когда увидите "
        f"его номер, — время начнётся, когда он подтвердит, что деньги пришли.</i>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📨 Подать заявку",
                                  callback_data=f"p_rq_{sp['id']}_{code}_{h}_{hours}")],
            _back(f"p_q_{code}_{h}_{hours}_0")]))


class Renting(StatesGroup):
    phone = State()


@router.callback_query(F.data.startswith("p_rq_"))
async def ask_request(call: CallbackQuery, state: FSMContext):
    _, _, spot_id, code, h, hours = call.data.split("_")
    await call.answer()
    me = await person(call.from_user.id)
    if not me or not me.get("phone"):
        # Номер нужен владельцу: он увидит, кому сдал, и сможет
        # позвонить, если машина встала не туда или не уехала.
        await state.set_state(Renting.phone)
        await state.update_data(spot=int(spot_id), code=code, h=h, hours=int(hours))
        await call.message.answer(
            "Владельцу нужен ваш номер — чтобы знать, кому сдал место. "
            "Нажмите кнопку внизу.", reply_markup=PHONE_KB)
        return
    await request(call.message, call.from_user, int(spot_id), code, h, int(hours))


@router.message(Renting.phone, F.contact)
async def got_phone(message: Message, state: FSMContext):
    await save_person(message.from_user, message.contact.phone_number)
    data = await state.get_data()
    await state.clear()
    await message.answer("Спасибо, номер сохранён.", reply_markup=ReplyKeyboardRemove())
    await request(message, message.from_user, data["spot"], data["code"],
                  data["h"], data["hours"])


@router.message(Renting.phone)
async def need_button(message: Message):
    await message.answer("Нажмите кнопку «📱 Отправить мой номер» внизу экрана.",
                         reply_markup=PHONE_KB)


async def request(target, user, spot_id: int, code: str, h: str, hours: int):
    """Заявка владельцу. Окно сразу занято для остальных: иначе двое
    переведут деньги за одно и то же время."""
    sp = await spot(spot_id)
    if not sp or not sp["active"]:
        await target.answer("Место больше не сдаётся.")
        return
    house = await house_of_spot(sp, user.id)
    if not house:
        await target.answer("Это место вам недоступно: сдавать и снимать могут "
                            "только соседи из одного домового чата.")
        return
    start = await window_start(code, h)
    taken = (await taken_of({sp["id"]})).get(sp["id"], []) if start else []
    got = offer(sp, start, hours, taken, await balance(sp["owner_id"]),
                await percent_for(sp["owner_id"])) if start else None
    if not got:
        await target.answer("Это время уже недоступно. Найдите место заново.")
        return
    amount, fee = got
    tz = timedelta(hours=await tz_hours())
    starts, ends = start - tz, start - tz + timedelta(hours=hours)

    # Проверка и запись — одним запросом: двое, нажавшие одновременно,
    # не получат одно окно на двоих.
    row = await _one(
        f"""INSERT INTO {S}.park_rents
                (spot_id, owner_id, renter_id, hours, amount, fee, status,
                 created_at, starts_at, ends_at)
            SELECT $1, $2, $3, $4, $5, $6, 'wait', $7, $8, $9
            WHERE NOT EXISTS (SELECT 1 FROM {S}.park_rents
                              WHERE spot_id=$1 AND status IN ('wait','booked','active')
                                AND starts_at < $9 AND ends_at > $8)
            RETURNING id""",
        spot_id, sp["owner_id"], user.id, hours, amount, fee, utcnow(), starts, ends)
    if not row:
        await target.answer("Это время только что заняли — выберите другое.")
        return

    when = window_label(start, hours)
    owner = await person(sp["owner_id"])
    renter = await person(user.id)
    pay = (f"Переведите <b>{rub(amount)}</b> владельцу по СБП:\n"
           f"{contact_line(owner, house)}\n\n"
           f"Как только владелец подтвердит, что деньги пришли, место ваше."
           if amount else
           f"Это бесплатно. Владелец: {contact_line(owner, house)}\n\n"
           f"Ждём, пока он подтвердит.")
    await target.answer(
        f"📨 <b>Заявка отправлена</b>\n\n{spot_line(sp)}\n{when}\n\n{pay}\n\n"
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
            f"🚗 <b>Заявка на ваше место {spot_line(sp)}</b>\n\n"
            f"Когда: {when}\n"
            f"Кто: {contact_line(renter, house)}\n"
            f"К оплате {rub(amount)} на ваш номер.{fee_line}\n\n"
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


async def begin(r: dict):
    """Время пошло: отсчёт арендатору, весточка владельцу."""
    sp = await spot(r["spot_id"])
    try:
        counter = await BOT["bot"].send_message(
            r["renter_id"], await counter_text(r, sp), reply_markup=counter_kb(r["id"]))
        await _run(f"UPDATE {S}.park_rents SET counter_msg=$2 WHERE id=$1",
                   r["id"], counter.message_id)
    except Exception as e:
        logging.warning(f"Парковка: отсчёт арендатору не ушёл: {e}")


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
    now = utcnow()
    status = ACTIVE if r["starts_at"] <= now else BOOKED
    starts, ends = r["starts_at"], r["ends_at"]
    if status == ACTIVE and starts < now:
        # Пока владелец проверял перевод, время уже шло. Оплачено —
        # столько-то часов, и их отсчитываем от подтверждения, если
        # за ними не стоит чужая бронь.
        later = now + timedelta(hours=r["hours"])
        clash = await _one(f"""SELECT 1 FROM {S}.park_rents
                               WHERE spot_id=$1 AND id<>$2
                                 AND status IN ('wait','booked','active')
                                 AND starts_at < $3 AND ends_at > $4""",
                           r["spot_id"], r["id"], later, ends)
        if not clash:
            starts, ends = now, later
    done = await _run(f"""UPDATE {S}.park_rents SET status=$2, starts_at=$3, ends_at=$4
                          WHERE id=$1 AND status='wait'""",
                      r["id"], status, starts, ends)
    if not done.endswith("1"):
        await call.answer("Заявка уже не ждёт", show_alert=True)
        return
    await charge(r["owner_id"], r["fee"])
    await call.answer("Подтверждено")
    await call.message.edit_reply_markup(reply_markup=None)

    sp = await spot(r["spot_id"])
    renter = await person(r["renter_id"])
    owner = await person(r["owner_id"])
    when = window_label(await to_local(starts), r["hours"])
    await call.message.answer(
        f"✅ Место сдано: {when}.\n\nАрендатор: {contact_line(renter)}"
        + (f"\n\nКомиссия {rub(r['fee'])} списана с баланса." if r["fee"] else ""))
    try:
        await BOT["bot"].send_message(
            r["renter_id"],
            f"✅ <b>Владелец подтвердил.</b> Место ваше: {when}.\n\n"
            f"{spot_line(sp)}\nВладелец: {contact_line(owner)}"
            + ("" if status == ACTIVE else
               "\n\nКогда время начнётся, пришлю отсчёт."))
    except Exception as e:
        logging.warning(f"Парковка: арендатор не узнал о подтверждении: {e}")
    if status == ACTIVE:
        await begin(await rent(r["id"]))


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
# АРЕНДАТОР: ПРОДЛИТЬ, УЕХАТЬ. ВЛАДЕЛЕЦ: «ЗАБЕРИТЕ МАШИНУ»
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
    if not covered(spot_rules(sp), ends_local, ends_local + timedelta(hours=1)):
        await call.answer("По графику владельца дальше место занимать нельзя.",
                          show_alert=True)
        return
    # Следующий час не должен задевать чужую бронь.
    nxt = await _one(f"""SELECT 1 FROM {S}.park_rents
                         WHERE spot_id=$1 AND id<>$2 AND status IN ('wait','booked','active')
                           AND starts_at < $3 AND ends_at > $4""",
                     r["spot_id"], r["id"], r["ends_at"] + timedelta(hours=1), r["ends_at"])
    if nxt:
        await call.answer("Следующий час уже забронировал другой сосед.", show_alert=True)
        return
    # Продление — тот же тариф с того часа, на котором остановились:
    # бесплатный час уже использован в начале.
    amount = price_for(r["hours"] + 1, sp["free_hours"], sp["price"], sp.get("day_price")) - \
        price_for(r["hours"], sp["free_hours"], sp["price"], sp.get("day_price"))
    fee = fee_for(amount, await percent_for(r["owner_id"]))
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


@router.callback_query(F.data.startswith("p_end_") | F.data.startswith("p_left_"))
async def drove_away(call: CallbackQuery):
    """«Уехал» — и раньше срока, и после «заберите машину»."""
    raw = call.data.split("_")[-1]
    r = await rent(int(raw))
    if not r or r["renter_id"] != call.from_user.id or r.get("left_at") \
            or r["status"] not in (ACTIVE, DONE):
        await call.answer("Уже отмечено")
        return
    now = utcnow()
    if r["status"] == ACTIVE:
        await _run(f"UPDATE {S}.park_rents SET status='done', ends_at=$2, left_at=$2 "
                   f"WHERE id=$1", r["id"], now)
    else:
        await _run(f"UPDATE {S}.park_rents SET left_at=$2 WHERE id=$1", r["id"], now)
    await call.answer("Спасибо!")
    try:
        await call.message.edit_text("🏁 Отметила: вы уехали. Спасибо!")
    except Exception:
        pass
    sp = await spot(r["spot_id"])
    try:
        await BOT["bot"].send_message(r["owner_id"],
                                      f"🏁 Сосед уехал с места {spot_line(sp)}.")
    except Exception:
        pass


def kick_kb(rent_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="🚗 Попросить забрать машину", callback_data=f"p_kick_{rent_id}")]])


def left_kb(rent_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="🏁 Я уехал", callback_data=f"p_left_{rent_id}")]])


def may_kick(r: dict, owner_id: int, now: datetime):
    """(можно ли, что сказать) — «заберите машину» от владельца.

    Только после конца оплаченного времени: до него машина стоит по
    праву. Не чаще раза в десять минут — это просьба, а не сирена. И не
    дольше двух суток после конца: дальше это разговор, а не кнопка.
    """
    if not r or r["owner_id"] != owner_id:
        return False, ""
    if r.get("left_at"):
        return False, "Сосед уже отметил, что уехал"
    if r["status"] != DONE or not r.get("ends_at") or r["ends_at"] > now:
        return False, "Оплаченное время ещё не кончилось"
    if now - r["ends_at"] > timedelta(hours=KICK_WINDOW_HOURS):
        return False, "Аренда кончилась давно — напишите соседу напрямую"
    if r.get("kicked_at") and now - r["kicked_at"] < timedelta(minutes=KICK_EVERY):
        return False, f"Уже напомнила — следующий раз через {KICK_EVERY} минут"
    return True, ""


@router.callback_query(F.data.startswith("p_kick_"))
async def kick(call: CallbackQuery):
    """Лично арендатору — не в чат: это дело двоих."""
    r = await rent(int(call.data[len("p_kick_"):]))
    now = utcnow()
    ok, why = may_kick(r, call.from_user.id, now)
    if not ok:
        await call.answer(why, show_alert=bool(why))
        return
    await _run(f"UPDATE {S}.park_rents SET kicked_at=$2 WHERE id=$1", r["id"], now)
    sp = await spot(r["spot_id"])
    owner = await person(r["owner_id"])
    ended = await to_local(r["ends_at"])
    try:
        await BOT["bot"].send_message(
            r["renter_id"],
            f"🚗 <b>Владелец просит забрать машину</b> с места {spot_line(sp)}.\n\n"
            f"Оплаченное время кончилось в {ended:%H:%M}.\n"
            f"Владелец: {contact_line(owner)}",
            reply_markup=left_kb(r["id"]))
        await call.answer("Написала соседу лично")
    except Exception:
        await call.answer("Сосед не получил сообщение — позвоните ему: номер "
                          "в подтверждении аренды.", show_alert=True)


@router.callback_query(F.data == "p_rents")
async def my_rents(call: CallbackQuery):
    await call.answer()
    rows = await _all(f"""SELECT * FROM {S}.park_rents
                          WHERE (renter_id=$1 OR owner_id=$1)
                            AND status IN ('wait','booked','active')
                          ORDER BY starts_at NULLS LAST, id""", call.from_user.id)
    if not rows:
        await call.message.answer("Сейчас аренд и броней нет.",
                                  reply_markup=InlineKeyboardMarkup(
                                      inline_keyboard=[_back("p_home")]))
        return
    for r in rows:
        sp = await spot(r["spot_id"])
        when = window_label(await to_local(r["starts_at"]), r["hours"]) \
            if r.get("starts_at") else ""
        mine = r["renter_id"] == call.from_user.id
        other_side = await person(r["owner_id"] if mine else r["renter_id"])
        if r["status"] == WAIT:
            await call.message.answer(f"📨 Заявка на {spot_line(sp)}, {when} — "
                                      f"ждёт ответа владельца.")
        elif r["status"] == BOOKED:
            await call.message.answer(
                f"📅 {'Вы сняли' if mine else 'Вы сдали'} {spot_line(sp)}: {when}.\n"
                f"{'Владелец' if mine else 'Арендатор'}: {contact_line(other_side)}")
        elif mine:
            await call.message.answer(await counter_text(r, sp), reply_markup=counter_kb(r["id"]))
        else:
            ends = await to_local(r["ends_at"])
            await call.message.answer(f"🅿️ {spot_line(sp)} сдано до {ends:%H:%M}.\n"
                                      f"Арендатор: {contact_line(other_side)}")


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
    [InlineKeyboardButton(text="Всегда: каждый день, круглые сутки", callback_data="p_sch_1234567_0_24")],
    [InlineKeyboardButton(text="Всегда: будни 9:00–19:00", callback_data="p_sch_12345_9_19")],
    [InlineKeyboardButton(text="Всегда: каждую ночь 20:00–8:00", callback_data="p_sch_1234567_20_8")],
    [InlineKeyboardButton(text="Всегда: выходные целиком", callback_data="p_sch_67_0_24")]])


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
    await message.answer(SCHEDULE_ASK, reply_markup=SCHEDULE_KB)


SCHEDULE_ASK = (
    "4. Когда место можно занимать?\n\n"
    "Кнопки «Всегда» — без конечной даты, пока не поставите на паузу. "
    "Или напишите своё, с датами:\n\n"
    "• «с 29 декабря по 7 января»\n"
    "• «1 января с 12 до 17»\n"
    "• «декабрь будни с 9 до 18»\n"
    "• «декабрь выходные»\n"
    "• «пн-пт 8-20», «каждый день 22-7»\n\n"
    "Несколько периодов — через точку с запятой: «декабрь будни 9-18; "
    "с 29 декабря по 7 января».")

TARIFF_ASK = (
    "5. Цена. Например:\n\n"
    "• «бесплатно»\n"
    "• «300 в час»\n"
    "• «2000 в сутки»\n"
    "• «300 в час, 2000 в сутки» — за сутки возьмётся не больше суточной\n"
    "• «1 час бесплатно, дальше 300 в час»")


async def _schedule_chosen(target, state: FSMContext, rules: list):
    first = rules[0]
    await state.update_data(rules=rules, days=first["d"], hour_from=first["f"],
                            hour_to=first["t"])
    await state.set_state(NewSpot.price)
    await target.answer(f"✅ {rules_label(rules)}.\n\n" + TARIFF_ASK)


@router.callback_query(NewSpot.schedule, F.data.startswith("p_sch_"))
async def new_schedule_button(call: CallbackQuery, state: FSMContext):
    _, _, days, a, b = call.data.split("_")
    await call.answer()
    await _schedule_chosen(call.message, state, [{"d": days, "f": int(a), "t": int(b)}])


@router.message(NewSpot.schedule, F.text)
async def new_schedule_text(message: Message, state: FSMContext):
    parsed = parse_schedule(message.text, (await local_now()).date())
    if not parsed:
        await message.answer("Не поняла график. Примеры: «с 29 декабря по 7 января», "
                             "«декабрь будни с 9 до 18».", reply_markup=SCHEDULE_KB)
        return
    await _schedule_chosen(message, state, parsed)


def parse_tariff(text: str):
    """(бесплатных часов, цена за час, цена за сутки) или None.

    «бесплатно», «300 в час», «2000 в сутки», «300 в час, 2000 в сутки»,
    «1 час бесплатно, дальше 1000», просто «300» — за час.
    """
    low = (text or "").lower().replace("ё", "е")
    low = re.sub(r"(\d)\s+(?=\d{3}\b)", r"\1", low)          # «2 000» → «2000»
    money = r"(\d+)\s*(?:₽|руб\w*|р\b\.?)?\s*"
    free = 0
    m = re.search(r"(\d+)\s*(?:час\w*|ч\b)\s*бесплат\w*", low)
    if m:
        free, low = min(int(m.group(1)), 24), low[:m.start()] + " " + low[m.end():]
    elif re.search(r"перв\w*\s+час\w*\s+бесплат", low):
        free, low = 1, re.sub(r"перв\w*\s+час\w*\s+бесплат\w*", " ", low)
    # Цена бывает и после слова: «сутки 5000», «за час 300». Сначала ищем
    # так — иначе в «дальше 1000 сутки 5000» сутками стала бы тысяча.
    day = 0
    m = (re.search(r"(?:сутки|сут\w*)\s*[-—:=]?\s*(\d+)", low)
         or re.search(money + r"(?:в|за|/)?\s*(?:сутки|сут\w*|день|дн\w*)", low))
    if m:
        day, low = int(m.group(1)), low[:m.start()] + " " + low[m.end():]
    hour = 0
    m = (re.search(r"\bчас\w*\s*[-—:=]?\s*(\d+)", low)
         or re.search(money + r"(?:в|за|/)?\s*(?:час\w*|ч\b)", low))
    if m:
        hour, low = int(m.group(1)), low[:m.start()] + " " + low[m.end():]
    left = [int(x) for x in re.findall(r"\d+", low)]
    if not hour and len(left) == 1:
        hour, left = left[0], []
    if left:
        return None
    if not (hour or day) and "бесплат" not in (text or "").lower():
        return None
    if not (hour or day):
        free = 0
    return free, hour, day


@router.message(NewSpot.price, F.text)
async def new_price(message: Message, state: FSMContext):
    parsed = parse_tariff(message.text)
    if not parsed or parsed[1] > 100_000 or parsed[2] > 1_000_000:
        await message.answer("Не поняла цену.\n\n" + TARIFF_ASK)
        return
    await state.update_data(free_hours=parsed[0], price=parsed[1], day_price=parsed[2])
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
    if TEST_HOUSE in mine:
        house_id, house = TEST_HOUSE, mine[TEST_HOUSE]
    await _run(
        f"""INSERT INTO {S}.park_spots (owner_id, place, floor, landmark, days,
                hour_from, hour_to, free_hours, price, house_id, rules, day_price)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)""",
        message.from_user.id, data["place"], data["floor"], data["landmark"],
        data["days"], data["hour_from"], data["hour_to"],
        data["free_hours"], data["price"], house_id,
        json.dumps(data.get("rules") or [], ensure_ascii=False), data.get("day_price") or 0)
    sp = {"place": data["place"], "floor": data["floor"], "landmark": data["landmark"],
          "free_hours": data["free_hours"], "price": data["price"],
          "day_price": data.get("day_price") or 0}
    pct = await percent_for(message.from_user.id)
    note = ""
    if (data["price"] or data.get("day_price")) and pct:
        need = fee_for(price_for(data["free_hours"] + 1, data["free_hours"],
                                 data["price"], data.get("day_price")), pct)
        if await balance(message.from_user.id) < need:
            note = (f"\n\n⚠️ Чтобы место появилось в списке, пополните баланс: "
                    f"комиссия сервиса {pct}% с каждой сделки, на первый "
                    f"платный час нужно {rub(need)}. «💰 Баланс владельца».")
    await message.answer(
        f"✅ <b>Место {spot_line(sp)} сдаётся</b> — соседям из чата "
        f"«{html.escape(house)}».\n\n"
        f"Тариф: {tariff_line(sp)}\nГрафик: {rules_label(data.get('rules') or [])}"
        f"{note}", reply_markup=home_kb())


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
            f"Тариф: {tariff_line(sp)}\nГрафик: {rules_label(spot_rules(sp))}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="📅 График", callback_data=f"p_es_{sp['id']}"),
                InlineKeyboardButton(text="💰 Цена", callback_data=f"p_ep_{sp['id']}")], [
                InlineKeyboardButton(text=toggle, callback_data=f"p_t_{sp['id']}"),
                InlineKeyboardButton(text="🗑 Удалить", callback_data=f"p_d_{sp['id']}")]]))


class EditSpot(StatesGroup):
    schedule = State()
    price = State()


async def _own_spot(call: CallbackQuery, prefix: str):
    sp = await spot(int(call.data[len(prefix):]))
    if not sp or sp["owner_id"] != call.from_user.id:
        await call.answer("Это не ваше место", show_alert=True)
        return None
    await call.answer()
    return sp


@router.callback_query(F.data.startswith("p_es_"))
async def edit_schedule(call: CallbackQuery, state: FSMContext):
    sp = await _own_spot(call, "p_es_")
    if not sp:
        return
    await state.clear()
    await state.set_state(EditSpot.schedule)
    await state.update_data(spot=sp["id"])
    await call.message.answer(
        f"📅 Сейчас: {rules_label(spot_rules(sp))}.\n\n"
        + SCHEDULE_ASK.split(". ", 1)[1], reply_markup=SCHEDULE_KB)


async def _save_schedule(target, state: FSMContext, rules: list):
    data = await state.get_data()
    await state.clear()
    first = rules[0]
    await _run(f"""UPDATE {S}.park_spots SET rules=$2, days=$3, hour_from=$4, hour_to=$5
                   WHERE id=$1""", data["spot"], json.dumps(rules, ensure_ascii=False),
               first["d"], first["f"], first["t"])
    await target.answer(f"✅ Новый график: {rules_label(rules)}.", reply_markup=home_kb())


@router.callback_query(EditSpot.schedule, F.data.startswith("p_sch_"))
async def edit_schedule_button(call: CallbackQuery, state: FSMContext):
    _, _, days, a, b = call.data.split("_")
    await call.answer()
    await _save_schedule(call.message, state, [{"d": days, "f": int(a), "t": int(b)}])


@router.message(EditSpot.schedule, F.text.regexp(r"^[^/]"))
async def edit_schedule_text(message: Message, state: FSMContext):
    rules = parse_schedule(message.text, (await local_now()).date())
    if not rules:
        await message.answer("Не поняла график. Примеры: «с 29 декабря по 7 января», "
                             "«декабрь будни с 9 до 18».", reply_markup=SCHEDULE_KB)
        return
    await _save_schedule(message, state, rules)


@router.callback_query(F.data.startswith("p_ep_"))
async def edit_price(call: CallbackQuery, state: FSMContext):
    sp = await _own_spot(call, "p_ep_")
    if not sp:
        return
    await state.clear()
    await state.set_state(EditSpot.price)
    await state.update_data(spot=sp["id"])
    await call.message.answer(f"💰 Сейчас: {tariff_line(sp)}.\n\n"
                              + TARIFF_ASK.split(". ", 1)[1])


@router.message(EditSpot.price, F.text.regexp(r"^[^/]"))
async def edit_price_text(message: Message, state: FSMContext):
    parsed = parse_tariff(message.text)
    if not parsed or parsed[1] > 100_000 or parsed[2] > 1_000_000:
        await message.answer("Не поняла цену.\n\n" + TARIFF_ASK)
        return
    data = await state.get_data()
    await state.clear()
    await _run(f"UPDATE {S}.park_spots SET free_hours=$2, price=$3, day_price=$4 WHERE id=$1",
               data["spot"], *parsed)
    sp = {"free_hours": parsed[0], "price": parsed[1], "day_price": parsed[2]}
    await message.answer(f"✅ Новая цена: {tariff_line(sp)}.", reply_markup=home_kb())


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
    ahead = await _one(f"""SELECT 1 FROM {S}.park_rents WHERE spot_id=$1
                           AND status IN ('wait','booked','active')""", sp["id"])
    if ahead:
        await call.answer("На место есть заявка или бронь — удалить можно после неё. "
                          "Чтобы не брали новые, нажмите «Пауза».", show_alert=True)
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
    if config.is_admin(call.from_user.id):
        await call.message.answer(
            f"💰 <b>Вы владелица сервиса</b>\n\n"
            f"С ваших мест комиссия не берётся — пополнять ничего не нужно.\n\n"
            f"С остальных владельцев — {pct}% с каждой платной аренды. Они "
            f"пополняют баланс переводом вам, вы подтверждаете кнопкой.\n\n"
            f"<b>Куда им переводить:</b> {html.escape(hint) if hint else '❗ не задано'}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="✏️ Реквизиты для пополнения",
                                      callback_data="p_payset")],
                [InlineKeyboardButton(text="⇦", callback_data="p_home")]]))
        return
    text = (f"💰 <b>Баланс владельца: {rub(await balance(call.from_user.id))}</b>\n\n"
            f"Сервис берёт {pct}% с каждой подтверждённой платной аренды — "
            f"списывается с этого баланса. Бесплатные аренды без комиссии.")
    rows = []
    if hint:
        text += f"\n\n<b>Как пополнить:</b>\n{html.escape(hint)}"
        rows.append([InlineKeyboardButton(text="📨 Я перевёл", callback_data="p_top")])
    else:
        text += ("\n\nПополнение ещё не открыто: владелица сервиса пока не "
                 "указала реквизиты. Как только укажет, здесь появится кнопка.")
    rows.append([InlineKeyboardButton(text="⇦", callback_data="p_home")])
    await call.message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


class PaySet(StatesGroup):
    hint = State()


@router.callback_query(F.data == "p_payset")
async def payset_ask(call: CallbackQuery, state: FSMContext):
    if not config.is_admin(call.from_user.id):
        await call.answer()
        return
    await call.answer()
    await state.set_state(PaySet.hint)
    await call.message.answer(
        "Напишите, куда владельцам мест переводить пополнение — одной строкой. "
        "Например: «СБП +7 999 123-45-67, Т-банк, Татьяна».\n\n"
        "<i>Это увидят только владельцы мест в «Балансе».</i>")


@router.message(PaySet.hint, F.text.regexp(r"^[^/]"))
async def payset_save(message: Message, state: FSMContext):
    if not config.is_admin(message.from_user.id):
        return
    await state.clear()
    await database.set_setting(PAY_KEY, message.text.strip()[:400])
    await message.answer("✅ Реквизиты сохранены. Владельцы мест увидят их в «Балансе».",
                         reply_markup=home_kb())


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
    if len(parts) >= 2 and parts[1] in ("тест", "test"):
        await test_mode(message, parts[2].strip().lower() if len(parts) > 2 else "")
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
        f"<code>/админ пополнение СБП +7… Т-банк, Имя</code>\n"
        f"<code>/админ тест</code> — тестовый дом без домового чата")


async def test_mode(message: Message, word: str):
    import secrets
    found = await houses()
    if word in ("выкл", "off"):
        found.pop(TEST_HOUSE, None)
        await save_houses(found)
        await database.set_setting(TEST_CODE_KEY, "")
        await message.answer(f"🧪 «{TEST_TITLE}» выключен: его места больше никому "
                             f"не видны, ссылка-приглашение не действует.")
        return
    found[TEST_HOUSE] = TEST_TITLE
    await save_houses(found)
    await add_test_member(message.from_user.id)
    code = await database.get_setting(TEST_CODE_KEY)
    if not code:
        code = secrets.token_hex(4)
        await database.set_setting(TEST_CODE_KEY, code)
    link = f"https://t.me/{BOT['username'].lstrip('@')}?start=test_{code}"
    await message.answer(
        f"🧪 <b>{TEST_TITLE} включён</b>\n\n"
        f"Вы в нём. Теперь /start — и можно:\n"
        f"• «Сдать место» — оно уйдёт в тестовый дом;\n"
        f"• «Найти место» — в тестовом доме видно и своё место, его можно "
        f"снять самой: заявка, подтверждение и «заберите машину» придут вам "
        f"с обеих сторон.\n\n"
        f"Чтобы проверить вдвоём, отправьте второму аккаунту ссылку:\n{link}\n\n"
        f"Выключить: <code>/админ тест выкл</code>")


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

    # Бронь дождалась своего часа
    for r in await _all(f"""UPDATE {S}.park_rents SET status='active'
                            WHERE status='booked' AND starts_at <= $1
                            RETURNING *""", now):
        sp = await spot(r["spot_id"])
        try:
            await bot.send_message(r["owner_id"],
                                   f"🚗 Началась аренда вашего места {spot_line(sp)} "
                                   f"по брони — до {(await to_local(r['ends_at'])):%H:%M}.")
        except Exception:
            pass
        await begin(r)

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
        # Каждому — своё и лично: арендатору «освободите», владельцу —
        # кнопка на случай, если машина осталась стоять.
        for who, text, kb in (
                (r["renter_id"], f"🏁 Оплаченное время на месте {spot_line(sp)} "
                                 f"вышло. Освободите место, пожалуйста, и "
                                 f"отметьте, что уехали.", left_kb(r["id"])),
                (r["owner_id"], f"🏁 Аренда вашего места {spot_line(sp)} "
                                f"закончилась. Если машина ещё стоит — "
                                f"кнопка ниже напишет соседу лично.", kick_kb(r["id"]))):
            try:
                await bot.send_message(who, text, reply_markup=kb)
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
