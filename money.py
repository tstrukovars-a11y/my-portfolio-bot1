# money.py — «💸 Мои деньги»: что предстоит заплатить, что уже потрачено
# и мероприятия с датами — только для владелицы.
#
# Владелица, 21.12.2026: «10 число я пишу заплатить за квартиру 40 тысяч.
# планировщик должен считать предстоящие расходы. и после даты спрашивать
# в следующем месяце закладываем кварплату» … «не только планировать.
# сходила в магазин пишу купила одежду столько» … «план выставок: когда
# платить сколько, когда подача работ, какие требования, когда вернисаж,
# когда забирать работы, адрес».
#
# Решения владелицы:
#   • раздел только её — не календарь семей и не для подписчиков;
#   • записывается фразой; короткие фразы бот разбирает сам, без ИИ и
#     бесплатно; длинный план мероприятия (много дат и адресов) разбирает
#     ИИ и показывает, что понял, до сохранения;
#   • рубли по умолчанию, другие валюты по значку; валюты не складываются.
#
# Три вида записей в одной таблице:
#   fact — уже потрачено (купила, оплатила): идёт в статистику;
#   plan — предстоит заплатить: идёт в «предстоящие», после даты бот
#          спрашивает, оплачено ли, и закладывать ли на следующий месяц;
#   step — дата без денег (подача работ, вернисаж): напоминание накануне.
import asyncio
import calendar
import html
import json
import logging
import re
from datetime import date, timedelta

from aiogram import Router, F, Bot
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State
from aiogram.types import (CallbackQuery, Message, InlineKeyboardMarkup,
                           InlineKeyboardButton)

import config
import database

router = Router()

DEFAULT_CURRENCY = "RUB"
SIGNS = {"RUB": "₽", "USD": "$", "EUR": "€", "ILS": "₪", "GBP": "£"}
MODEL = "claude-haiku-5-5"   # только для длинных планов мероприятий

MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля",
          "августа", "сентября", "октября", "ноября", "декабря"]
MONTHS_NOM = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль",
              "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"]
MONTHS_IN = ["январе", "феврале", "марте", "апреле", "мае", "июне", "июле",
             "августе", "сентябре", "октябре", "ноябре", "декабре"]
WD_SHORT = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


class Money(StatesGroup):
    input = State()      # раздел открыт: любая фраза — запись
    amount = State()     # «оплатила другую сумму»


# ═════════════════════════ разбор фразы ═════════════════════════

# Ключевое слово → (как назвать, категория). Порядок важен: первое
# совпадение побеждает, поэтому «кредит за квартиру» — кредит.
TOPICS = [
    (("кредит", "ипотек", "рассрочк"), "Кредит", "Кредиты"),
    (("кварплат", "квартир", "жкх", "коммунал", "аренд"), "Квартира", "Жильё"),
    (("интернет", "связь", "телефон"), "Связь", "Жильё"),
    (("продукт", "еда", "еду"), "Продукты", "Еда"),
    (("кафе", "ресторан", "кофе", "обед", "ужин"), None, "Еда"),
    (("одежд", "обув", "платье", "куртк"), "Одежда", "Одежда"),
    (("массаж",), "Массаж", "Здоровье и красота"),
    (("врач", "аптек", "лекарств", "анализ", "стоматолог"), None, "Здоровье и красота"),
    (("маникюр", "стрижк", "парикмахер", "косметолог"), None, "Здоровье и красота"),
    (("турнир",), "Турнир", "Спорт"),
    (("теннис", "корт", "тренировк", "фитнес", "бассейн"), None, "Спорт"),
    (("коньк",), "Коньки", "Досуг"),
    (("кино", "театр", "концерт", "музей"), None, "Досуг"),
    (("выставк", "вернисаж", "холст", "краск", "багет"), None, "Творчество"),
    (("такси", "бензин", "метро", "парковк", "билет"), None, "Транспорт"),
]
OTHER = "Другое"

FACT_RE = re.compile(r"\b(купил\w*|оплатил\w*|заплатил\w*|потратил\w*|отдал\w*|"
                     r"сходил\w*|взял\w*|оплата|покупка|потрачено)\b", re.I)
PLAN_RE = re.compile(r"\b(заплатить|оплатить|запланир\w*|заложить|закладыва\w*|"
                     r"надо|нужно|предстоит|будет|внести|напомни\w*|план)\b", re.I)
REPEAT_RE = re.compile(r"\b(повтор\w*)\b", re.I)
SAME_RE = re.compile(r"\b(так\w*\s+же\s+сумм\w*|так\w*\s+сумм\w*|столько\s+же|ту\s+же\s+сумм\w*)\b", re.I)

CURRENCY_WORDS = [
    (r"₽|руб\w*|р\.", "RUB"), (r"€|евро|eur", "EUR"), (r"\$|долл\w*|usd", "USD"),
    (r"₪|шек\w*|ils", "ILS"), (r"£|фунт\w*|gbp", "GBP"),
]
_CUR = "|".join(f"(?:{p})" for p, _ in CURRENCY_WORDS)
AMOUNT_RE = re.compile(
    rf"(?:(?P<pre>{_CUR})\s*)?"
    r"(?<![\d:/])(?P<num>\d{1,3}(?:[ \u00a0]\d{3})+|\d+(?:[.,]\d{1,2})?)(?![\d:/])"
    r"\s*(?P<mult>тысяч\w*|тыс\.?|т\.(?=\s|$)|к(?![а-яё]))?"
    rf"\s*(?P<post>{_CUR})?", re.I)


def _currency(word: str):
    word = (word or "").lower()
    for pattern, code in CURRENCY_WORDS:
        if re.fullmatch(pattern, word, re.I):
            return code
    return None


def _cut(text: str, m) -> str:
    return text[:m.start()] + " " + text[m.end():]


def add_month(d: date, months: int = 1, day: int = None) -> date:
    y, m = divmod(d.month - 1 + months, 12)
    y, m = d.year + y, m + 1
    return date(y, m, min(day or d.day, calendar.monthrange(y, m)[1]))


def pick_date(text: str, today: date):
    """(дата | None, остаток). Сверх календарного разбора: «10 числа»,
    «в следующем месяце», «в следующую пятницу», «через неделю»."""
    import planner
    low = text.lower()
    next_month = re.search(r"\b(в|на)?\s*следующ\w*\s+месяц\w*\b|\bсл\.?\s+месяц\w*\b", low)
    if next_month:
        text = _cut(text, next_month)
        low = text.lower()
    m = re.search(r"\b(?:на\s+)?(\d{1,2})\s*(?:-?(?:го|е|ое))?\s*числ\w*", low)
    if m:
        day = int(m.group(1))
        if 1 <= day <= 31:
            rest = _cut(text, m)
            if next_month:
                return add_month(today, 1, day), rest
            this = add_month(today, 0, day)
            return (this if this >= today else add_month(today, 1, day)), rest
    if next_month:
        return add_month(today, 1), text
    m = re.search(rf"\b(?:на\s+|в\s+|во\s+)?(?:след\w*|сл\.?)\s+({planner.WD_RE})\b", low)
    if m:
        wd = planner.WD_WORDS[m.group(1)]
        return today + timedelta(days=(wd - today.weekday() - 1) % 7 + 1), _cut(text, m)
    m = re.search(r"\bчерез\s+(\d+\s+)?(дн\w*|день|недел\w*|месяц\w*)\b", low)
    if m:
        n = int(m.group(1) or 1)
        unit = m.group(2)
        if unit.startswith("недел"):
            return today + timedelta(weeks=n), _cut(text, m)
        if unit.startswith("месяц"):
            return add_month(today, n), _cut(text, m)
        return today + timedelta(days=n), _cut(text, m)
    m = re.search(r"\bвчера\b", low)
    if m:
        return today - timedelta(days=1), _cut(text, m)
    got, rest = planner._pick_date(text, today)
    if got and not re.search(r"\d{4}", text) and got.year > today.year \
            and FACT_RE.search(low):
        # «купила 20.12» в январе — это прошлый декабрь, а не следующий
        got = got.replace(year=got.year - 1)
    return got, rest


def pick_amount(text: str):
    """(сумма | None, валюта | None, остаток)"""
    for m in AMOUNT_RE.finditer(text):
        raw = re.sub(r"[ \u00a0]", "", m.group("num")).replace(",", ".")
        try:
            value = float(raw)
        except ValueError:
            continue
        if m.group("mult"):
            value *= 1000
        if value <= 0:
            continue
        cur = _currency(m.group("pre") or "") or _currency(m.group("post") or "")
        return round(value, 2), cur, _cut(text, m)
    return None, None, text


def topic(text: str):
    low = text.lower()
    for words, title, cat in TOPICS:
        # с начала слова: иначе «еду» находится в «следующем»
        if any(re.search(r"(?<![а-яё])" + w, low) for w in words):
            return title, cat      # title None — назвать словами из фразы
    return None, OTHER


FILLER = re.compile(r"\b(за|на|в|во|по|и|с|сумм\w*|такую|такой|столько|же|ту|"
                    r"сегодня|числа|число|снова|ещё|еще|мне|я)\b", re.I)


def _title(rest: str, known: str) -> str:
    if known:
        return known
    rest = FACT_RE.sub(" ", rest)
    rest = PLAN_RE.sub(" ", rest)
    rest = REPEAT_RE.sub(" ", rest)
    rest = FILLER.sub(" ", rest)
    rest = re.sub(r"[^\w\s«»\"'-]", " ", rest)
    rest = " ".join(rest.split())
    return (rest[:1].upper() + rest[1:])[:60] if rest else ""


def _repeat(low: str):
    if re.search(r"\bкажд\w*\s+месяц|\bежемесячн", low):
        return "month"
    if re.search(r"\bкажд\w*\s+(недел|понедельник|вторник|сред|четверг|пятниц|суббот|воскресень)|\bеженедельн", low):
        return "week"
    if re.search(r"\bкажд\w*\s+год|\bежегодн", low):
        return "year"
    return None


def parse_segment(text: str, today: date, prev: dict = None) -> dict:
    low = text.lower()
    day, rest = pick_date(text, today)
    import planner
    _, rest = planner._pick_time(rest)
    amount, cur, rest = pick_amount(rest)
    is_fact = bool(FACT_RE.search(low))
    is_plan = bool(PLAN_RE.search(low)) or bool(REPEAT_RE.search(low))
    title, cat = topic(rest)
    inherit = prev and (amount is None and (SAME_RE.search(low) or is_plan)
                        or REPEAT_RE.search(low) or not (title or _title(rest, None)))
    if inherit and prev:
        if amount is None:
            amount, cur = prev.get("amount"), prev.get("currency")
        if not title and (REPEAT_RE.search(low) or not _title(rest, None)):
            title, cat = prev["title"], prev["category"]
    if is_plan and not is_fact or (day and day > today and not is_fact):
        kind = "plan" if amount else "step"
        day = day or today
    else:
        kind = "fact"
        day = min(day or today, today)
    if kind == "step":
        title = None    # «забрать работы с выставки» — так и назвать, не «Выставка»
    return {"kind": kind, "title": _title(rest, title) or "Без названия", "category": cat,
            "amount": amount, "currency": cur or (prev or {}).get("currency") or DEFAULT_CURRENCY,
            "on_date": day, "repeat": _repeat(low) if kind != "fact" else None}


SPLIT_RE = re.compile(r"\.(?=\s+[А-ЯЁA-Z])|(?<!\bсл)(?<!\bр)(?<!\bт)(?<!\bтыс)\.(?=\s|$)|[;\n]+|,\s*(?=(?:и\s+)?(?:запланир|повтор|"
                      r"в\s+следующ|на\s+след|сл\.?\s|напомн))|\s+и\s+(?=запланир|повтор)",
                      re.I)


# Внутри одной фразы «оплатила массаж 4000 на сл. пятницу запланировать
# повтор» — трата и план без запятой. Режем после суммы там, где
# начинается будущее: дата вперёд или слово «запланировать/повтор».
FUTURE_RE = re.compile(r"\b(?:на|в|во)\s+(?:след\w*|сл\.?)\s|\bв\s+следующ|\bчерез\b|"
                       r"\bзапланир|\bповтор|\bнапомн", re.I)


def _split_fact_plan(part: str) -> list:
    if not (FACT_RE.search(part) and (PLAN_RE.search(part) or REPEAT_RE.search(part))):
        return [part]
    amount = AMOUNT_RE.search(part)
    if not amount:
        return [part]
    m = FUTURE_RE.search(part, amount.end())
    if not m:
        return [part]
    return [part[:m.start()], part[m.start():]]


def parse_entry(text: str, today: date) -> list:
    """Фраза → записи. «оплатила массаж 4000, повтор в след пятницу» — две:
    трата сегодня и план на пятницу с той же суммой."""
    items, prev = [], None
    parts = [p for chunk in SPLIT_RE.split(text or "") for p in _split_fact_plan(chunk or "")]
    for part in parts:
        part = (part or "").strip()
        if not part or not re.search(r"[а-яёa-z\d]", part, re.I):
            continue
        item = parse_segment(part, today, prev)
        if item["amount"] is None and item["kind"] == "fact":
            continue     # ни суммы, ни даты в будущем — записывать нечего
        items.append(item)
        prev = item
    return items


def looks_like_event(text: str) -> bool:
    """Длинный план с несколькими датами — разбирает ИИ, а не правила."""
    dates = len(re.findall(r"\b\d{1,2}[./]\d{1,2}\b|\b\d{1,2}\s+(?:январ|феврал|март|"
                           r"апрел|ма[яй]|июн|июл|август|сентябр|октябр|ноябр|декабр)",
                           text.lower()))
    return dates >= 2 and len(text) > 120 or len(text) > 400


# ═════════════════════════ деньги словами ═════════════════════════


def fmt_money(amount, currency: str) -> str:
    value = float(amount or 0)
    shown = f"{value:,.2f}".replace(",", " ").replace(".00", "")
    sign = SIGNS.get((currency or DEFAULT_CURRENCY).upper(), currency)
    return f"{shown} {sign}" if currency in ("RUB", "ILS", None) else f"{sign}{shown}"


def totals(items: list) -> str:
    sums = {}
    for i in items:
        if i.get("amount"):
            sums[i["currency"]] = sums.get(i["currency"], 0) + float(i["amount"])
    return " + ".join(fmt_money(v, k) for k, v in sorted(sums.items())) or "0 ₽"


def day_label(d: date, today: date = None) -> str:
    today = today or date.today()
    if d == today:
        return "сегодня"
    if d == today + timedelta(days=1):
        return "завтра"
    return f"{d.day} {MONTHS[d.month - 1]}" + (f" {d.year}" if d.year != today.year else "") \
        + f", {WD_SHORT[d.weekday()]}"


def item_line(i: dict, today: date = None) -> str:
    money = f" — <b>{fmt_money(i['amount'], i['currency'])}</b>" if i.get("amount") else ""
    rep = {"month": " 🔁 каждый месяц", "week": " 🔁 каждую неделю",
           "year": " 🔁 каждый год"}.get(i.get("repeat") or "", "")
    return f"{day_label(i['on_date'], today)} · {html.escape(i['title'])}{money}{rep}"


def saved_text(items: list, today: date) -> str:
    lines = []
    for i in items:
        head = {"fact": "💸 Потрачено", "plan": "🗓 Запланировано",
                "step": "📌 Напомню"}[i["kind"]]
        cat = f" · {i['category']}" if i["kind"] == "fact" else ""
        lines.append(f"{head}: {item_line(i, today)}{cat}")
    return "\n".join(lines)


# ═════════════════════════ база ═════════════════════════

_ready = False


async def _pool():
    global _ready
    pool = await database.get_pool()
    if not _ready:
        async with pool.acquire() as conn:
            await conn.execute(f"""
            CREATE TABLE IF NOT EXISTS {database.SCHEMA}.money_items (
                id SERIAL PRIMARY KEY,
                owner_id BIGINT NOT NULL,
                kind TEXT NOT NULL,                 -- fact | plan | step
                title TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'Другое',
                amount NUMERIC(12, 2),
                currency TEXT NOT NULL DEFAULT 'RUB',
                on_date DATE NOT NULL,
                repeat TEXT,                        -- month | week | year
                status TEXT NOT NULL DEFAULT 'open', -- open | paid | skipped | done
                event_id INTEGER,
                note TEXT,
                asked_on DATE,
                notified_on DATE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""")
            await conn.execute(f"""
            CREATE TABLE IF NOT EXISTS {database.SCHEMA}.money_events (
                id SERIAL PRIMARY KEY,
                owner_id BIGINT NOT NULL,
                title TEXT NOT NULL,
                place TEXT,
                address TEXT,
                requirements TEXT,
                note TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""")
        _ready = True
    return pool


ITEM_FIELDS = ("kind", "title", "category", "amount", "currency", "on_date", "repeat",
               "status", "event_id", "note", "asked_on", "notified_on")


async def add_item(owner_id: int, item: dict) -> int:
    pool = await _pool()
    async with pool.acquire() as conn:
        return await conn.fetchval(
            f"INSERT INTO {database.SCHEMA}.money_items (owner_id, kind, title, category, "
            f"amount, currency, on_date, repeat, event_id, note, status) "
            f"VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11) RETURNING id",
            owner_id, item["kind"], item["title"][:80], item.get("category") or OTHER,
            item.get("amount"), item.get("currency") or DEFAULT_CURRENCY, item["on_date"],
            item.get("repeat"), item.get("event_id"), item.get("note"),
            "paid" if item["kind"] == "fact" else "open")


async def update_item(item_id: int, owner_id: int, **fields):
    sets, args = [], []
    for key, value in fields.items():
        if key in ITEM_FIELDS:
            args.append(value)
            sets.append(f"{key} = ${len(args) + 2}")
    if not sets:
        return
    pool = await _pool()
    async with pool.acquire() as conn:
        await conn.execute(f"UPDATE {database.SCHEMA}.money_items SET {', '.join(sets)} "
                           f"WHERE id = $1 AND owner_id = $2", item_id, owner_id, *args)


async def get_item(item_id: int, owner_id: int):
    pool = await _pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(f"SELECT * FROM {database.SCHEMA}.money_items "
                                  f"WHERE id = $1 AND owner_id = $2", item_id, owner_id)
    return dict(row) if row else None


async def delete_items(ids: list, owner_id: int):
    pool = await _pool()
    async with pool.acquire() as conn:
        await conn.execute(f"DELETE FROM {database.SCHEMA}.money_items "
                           f"WHERE id = ANY($1::int[]) AND owner_id = $2", ids, owner_id)


async def items_between(owner_id: int, d_from: date, d_to: date, kinds=("fact",),
                        status=None) -> list:
    pool = await _pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"SELECT * FROM {database.SCHEMA}.money_items WHERE owner_id = $1 "
            f"AND on_date BETWEEN $2 AND $3 AND kind = ANY($4::text[]) "
            + ("AND status = $5 " if status else "")
            + "ORDER BY on_date, id",
            owner_id, d_from, d_to, list(kinds), *([status] if status else []))
    return [dict(r) for r in rows]


async def add_event(owner_id: int, ev: dict) -> int:
    pool = await _pool()
    async with pool.acquire() as conn:
        return await conn.fetchval(
            f"INSERT INTO {database.SCHEMA}.money_events (owner_id, title, place, address, "
            f"requirements, note) VALUES ($1, $2, $3, $4, $5, $6) RETURNING id",
            owner_id, (ev.get("title") or "Мероприятие")[:120], ev.get("place"),
            ev.get("address"), ev.get("requirements"), ev.get("note"))


async def get_event(event_id: int, owner_id: int):
    pool = await _pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(f"SELECT * FROM {database.SCHEMA}.money_events "
                                  f"WHERE id = $1 AND owner_id = $2", event_id, owner_id)
        steps = await conn.fetch(f"SELECT * FROM {database.SCHEMA}.money_items "
                                 f"WHERE event_id = $1 AND owner_id = $2 "
                                 f"ORDER BY on_date, id", event_id, owner_id)
    return (dict(row), [dict(s) for s in steps]) if row else (None, [])


async def events_upcoming(owner_id: int, today: date) -> list:
    """[(событие, ближайший этап)] — у которых ещё есть этапы впереди"""
    pool = await _pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"SELECT e.id, e.title, MIN(i.on_date) AS next_on FROM {database.SCHEMA}.money_events e "
            f"JOIN {database.SCHEMA}.money_items i ON i.event_id = e.id "
            f"WHERE e.owner_id = $1 AND i.on_date >= $2 GROUP BY e.id, e.title "
            f"ORDER BY next_on", owner_id, today)
    return [dict(r) for r in rows]


async def delete_event(event_id: int, owner_id: int):
    pool = await _pool()
    async with pool.acquire() as conn:
        await conn.execute(f"DELETE FROM {database.SCHEMA}.money_items "
                           f"WHERE event_id = $1 AND owner_id = $2", event_id, owner_id)
        await conn.execute(f"DELETE FROM {database.SCHEMA}.money_events "
                           f"WHERE id = $1 AND owner_id = $2", event_id, owner_id)


# ═════════════════════════ мероприятие из длинного текста ═════════════════════════

EVENT_PROMPT = (
    "Тебе присылают план мероприятия: выставки, турнира, поездки. Выпиши его "
    "в JSON без пояснений, только объект:\n"
    '{"title": "...", "place": "где проходит", "address": "адрес", '
    '"requirements": "требования к участникам/работам, коротко", '
    '"note": "что ещё важно", "steps": [{"what": "подача работ", '
    '"date": "ДД.ММ.ГГГГ", "time": "ЧЧ:ММ или пусто", "address": "если у '
    'этапа свой адрес", "amount": число или null, "currency": "RUB|EUR|USD|ILS"}]}\n'
    "Этапы — всё, у чего есть дата: оплата взноса, подача заявки, подача "
    "работ, вернисаж, работа выставки, вывоз работ. Оплата — отдельный "
    "этап с суммой. Год, если не указан, — ближайший будущий. Сегодня "
    "{today}. Чего нет в тексте — не придумывай, оставь пустым.")


def _event_from_json(raw: str, today: date) -> dict:
    m = re.search(r"\{.*\}", raw or "", re.S)
    if not m:
        return {}
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return {}
    import planner
    steps = []
    for s in data.get("steps") or []:
        got, _ = planner._pick_date(str(s.get("date") or ""), today)
        if not got or not (s.get("what") or "").strip():
            continue
        try:
            amount = float(s["amount"]) if s.get("amount") not in (None, "") else None
        except (TypeError, ValueError):
            amount = None
        what = s["what"].strip()
        if s.get("time"):
            what += f", {s['time']}"
        steps.append({"title": what[:80], "on_date": got, "amount": amount,
                      "currency": (s.get("currency") or DEFAULT_CURRENCY).upper()[:3],
                      "note": (s.get("address") or "").strip() or None})
    data["steps"] = sorted(steps, key=lambda s: s["on_date"])
    return data


async def read_event(text: str, today: date) -> dict:
    try:
        import block4_claude
        client = block4_claude.claude_client
    except Exception:
        client = None
    if client is None:
        return {"error": "ИИ не подключён — запишите этапы по одному фразами."}
    try:
        answer = await client.messages.create(
            model=MODEL, max_tokens=1500,
            system=EVENT_PROMPT.replace("{today}", today.strftime("%d.%m.%Y")),
            messages=[{"role": "user", "content": text[:6000]}])
        raw = "".join(b.text for b in answer.content if b.type == "text")
    except Exception as e:
        logging.error(f"Деньги: план мероприятия не разобрался — {e}")
        return {"error": "ИИ сейчас не ответил. Попробуйте ещё раз позже."}
    data = _event_from_json(raw, today)
    if not data.get("steps"):
        return {"error": "Дат в тексте не нашлось. Пришлите план с датами."}
    return data


def event_text(ev: dict, steps: list, today: date) -> str:
    lines = [f"🎨 <b>{html.escape(ev.get('title') or 'Мероприятие')}</b>"]
    if ev.get("place"):
        lines.append(f"📍 {html.escape(ev['place'])}")
    if ev.get("address"):
        lines.append(f"🏠 {html.escape(ev['address'])}")
    if ev.get("requirements"):
        lines += ["", f"📋 <b>Требования:</b> {html.escape(ev['requirements'])}"]
    lines += ["", "<b>Даты:</b>"]
    for s in steps:
        mark = "✅ " if s.get("status") in ("paid", "done") else ""
        line = f"{mark}{item_line(s, today)}"
        if s.get("note"):
            line += f"\n   📍 {html.escape(s['note'])}"
        lines.append(line)
    paid = [s for s in steps if s.get("amount")]
    if paid:
        lines += ["", f"Стоит всего: <b>{totals(paid)}</b>"]
    if ev.get("note"):
        lines += ["", f"<i>{html.escape(ev['note'])}</i>"]
    return "\n".join(lines)


async def save_event(owner_id: int, data: dict) -> int:
    event_id = await add_event(owner_id, data)
    for s in data["steps"]:
        title, cat = topic(data.get("title") or "")
        await add_item(owner_id, {
            "kind": "plan" if s.get("amount") else "step",
            "title": s["title"], "category": cat if title else OTHER,
            "amount": s.get("amount"), "currency": s.get("currency"),
            "on_date": s["on_date"], "event_id": event_id, "note": s.get("note")})
    return event_id


# ═════════════════════════ экраны ═════════════════════════


async def _today() -> date:
    import digest
    return (await digest._local_now()).date()


def _btn(text, data):
    return InlineKeyboardButton(text=text, callback_data=data)


def _kb(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[list(r) for r in rows])


HOW = ("Пишите сюда одной фразой:\n"
       "• <i>купила продукты 3500</i>\n"
       "• <i>10 числа заплатить за квартиру 40 тысяч</i>\n"
       "• <i>оплатила массаж 4000, повтор в след пятницу</i>\n"
       "• <i>оплата кредита 15000, запланировать в следующем месяце 15 числа "
       "такую же сумму</i>\n"
       "• <i>коньки в субботу 800</i>\n"
       "Длинный план выставки с датами и адресами — целиком, бот разберёт этапы.")


def by_category(facts: list) -> list:
    """[(категория, {валюта: сумма})] — от большей траты к меньшей"""
    cats = {}
    for f in facts:
        if f.get("amount"):
            per = cats.setdefault(f["category"], {})
            per[f["currency"]] = per.get(f["currency"], 0) + float(f["amount"])
    return sorted(cats.items(), key=lambda c: -sum(c[1].values()))


async def home_text(owner_id: int, today: date) -> str:
    month_end = add_month(today.replace(day=1), 1) - timedelta(days=1)
    next_end = add_month(today.replace(day=1), 2) - timedelta(days=1)
    ahead = await items_between(owner_id, today, next_end, ("plan", "step"), "open")
    this_month = [i for i in ahead if i["on_date"] <= month_end]
    later = [i for i in ahead if i["on_date"] > month_end and i["kind"] == "plan"]
    facts = await items_between(owner_id, today.replace(day=1), today)
    lines = [f"💸 <b>Мои деньги</b> · {MONTHS_NOM[today.month - 1].lower()}", ""]
    pay = [i for i in this_month if i["kind"] == "plan"]
    if this_month:
        lines.append(f"<b>Предстоит до конца месяца: {totals(pay)}</b>" if pay
                     else "<b>Впереди в этом месяце:</b>")
        lines += ["• " + item_line(i, today) for i in this_month[:10]]
        if len(this_month) > 10:
            lines.append(f"…и ещё {len(this_month) - 10} — в «📋 Предстоящее»")
    else:
        lines.append("До конца месяца ничего не запланировано.")
    if later:
        lines.append(f"В {MONTHS_IN[next_end.month - 1]} уже заложено: <b>{totals(later)}</b>")
    lines += ["", f"<b>Потрачено в {MONTHS_IN[today.month - 1]}: {totals(facts)}</b>"]
    cats = by_category(facts)
    if cats:
        lines.append(" · ".join(f"{c} {' + '.join(fmt_money(v, k) for k, v in per.items())}"
                                for c, per in cats[:6]))
    events = await events_upcoming(owner_id, today)
    if events:
        lines += ["", "<b>Мероприятия:</b>"]
        lines += [f"🎨 {html.escape(e['title'])} — ближайшее {day_label(e['next_on'], today)}"
                  for e in events[:5]]
    lines += ["", HOW]
    return "\n".join(lines)


def home_kb(events: list = ()) -> InlineKeyboardMarkup:
    rows = [[_btn("📋 Предстоящее", "mn_up"), _btn("📊 Траты", "mn_st_0")]]
    for e in events[:5]:
        rows.append([_btn(f"🎨 {e['title']}"[:40], f"mn_ev_{e['id']}")])
    rows.append([_btn("⇦ Назад", "own_menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _home(target, state: FSMContext, owner_id: int, edit: bool = False):
    today = await _today()
    await state.set_state(Money.input)
    text = await home_text(owner_id, today)
    kb = home_kb(await events_upcoming(owner_id, today))
    if edit:
        import screens
        await screens.show(target, text, reply_markup=kb)
    else:
        await target.answer(text, reply_markup=kb)


@router.message(F.text.regexp(r"^/(деньги|money)\b"))
async def money_command(message: Message, state: FSMContext):
    if not config.is_admin(message.from_user.id):
        return
    await _home(message, state, message.from_user.id)


@router.callback_query(F.data == "mn_home")
async def open_home(call: CallbackQuery, state: FSMContext):
    if not config.is_admin(call.from_user.id):
        await call.answer()
        return
    await call.answer()
    await _home(call, state, call.from_user.id, edit=True)


@router.message(Money.input, F.text & ~F.text.startswith("/"))
async def take_phrase(message: Message, state: FSMContext):
    if not config.is_admin(message.from_user.id):
        return
    today = await _today()
    text = message.text.strip()
    if looks_like_event(text):
        wait = await message.answer("🎨 Разбираю план, это несколько секунд…")
        data = await read_event(text, today)
        try:
            await wait.delete()
        except Exception:
            pass
        if data.get("error"):
            await message.answer(data["error"])
            return
        await state.update_data(event=_serial(data))
        await message.answer(event_text(data, data["steps"], today) + "\n\nСохранить?",
                             reply_markup=_kb([_btn("💾 Сохранить", "mn_evsave"),
                                               _btn("✖️ Не то", "mn_evno")]))
        return
    items = parse_entry(text, today)
    if not items:
        await message.answer("Не нашла суммы. Напишите, например: <i>купила продукты 3500</i>")
        return
    ids = [await add_item(message.from_user.id, i) for i in items]
    await message.answer(saved_text(items, today),
                         reply_markup=_kb([_btn("↩️ Отменить", "mn_undo_" + "-".join(map(str, ids))),
                                           _btn("💸 Мои деньги", "mn_home")]))


def _serial(data: dict) -> dict:
    out = dict(data)
    out["steps"] = [{**s, "on_date": s["on_date"].isoformat()} for s in data["steps"]]
    return out


def _unserial(data: dict) -> dict:
    out = dict(data)
    out["steps"] = [{**s, "on_date": date.fromisoformat(s["on_date"])} for s in data["steps"]]
    return out


@router.callback_query(F.data.regexp(r"^mn_undo_[\d-]+$"))
async def undo(call: CallbackQuery):
    if not config.is_admin(call.from_user.id):
        await call.answer()
        return
    ids = [int(x) for x in call.data[len("mn_undo_"):].split("-") if x]
    await delete_items(ids, call.from_user.id)
    await call.answer("Отменено")
    try:
        await call.message.edit_text("↩️ Отменено — ничего не записано.")
    except Exception:
        pass


@router.callback_query(F.data == "mn_evsave")
async def event_save(call: CallbackQuery, state: FSMContext):
    if not config.is_admin(call.from_user.id):
        await call.answer()
        return
    data = (await state.get_data()).get("event")
    await call.answer()
    if not data:
        return
    await state.update_data(event=None)
    event_id = await save_event(call.from_user.id, _unserial(data))
    await call.message.answer("💾 Сохранено. Накануне каждой даты напомню.",
                              reply_markup=_kb([_btn("🎨 Открыть", f"mn_ev_{event_id}")],
                                               [_btn("💸 Мои деньги", "mn_home")]))


@router.callback_query(F.data == "mn_evno")
async def event_drop(call: CallbackQuery, state: FSMContext):
    await call.answer()
    await state.update_data(event=None)
    await call.message.answer("Не сохранила. Можно прислать план ещё раз или записать "
                              "этапы по одному: <i>12 января подача работ</i>.")


@router.callback_query(F.data.regexp(r"^mn_ev_\d+$"))
async def event_open(call: CallbackQuery):
    if not config.is_admin(call.from_user.id):
        await call.answer()
        return
    await call.answer()
    ev, steps = await get_event(int(call.data.rsplit("_", 1)[1]), call.from_user.id)
    if not ev:
        return
    import screens
    await screens.show(call, event_text(ev, steps, await _today()),
                       reply_markup=_kb([_btn("🗑 Удалить мероприятие", f"mn_evdel_{ev['id']}")],
                                        [_btn("⇦ Мои деньги", "mn_home")]))


@router.callback_query(F.data.regexp(r"^mn_evdel_\d+$"))
async def event_delete(call: CallbackQuery, state: FSMContext):
    if not config.is_admin(call.from_user.id):
        await call.answer()
        return
    await delete_event(int(call.data.rsplit("_", 1)[1]), call.from_user.id)
    await call.answer("Удалено")
    await _home(call, state, call.from_user.id, edit=True)


@router.callback_query(F.data == "mn_up")
async def upcoming(call: CallbackQuery):
    if not config.is_admin(call.from_user.id):
        await call.answer()
        return
    await call.answer()
    await _upcoming_screen(call)


async def _upcoming_screen(call: CallbackQuery):
    today = await _today()
    items = await items_between(call.from_user.id, today - timedelta(days=31),
                                today + timedelta(days=92), ("plan", "step"), "open")
    lines = ["📋 <b>Предстоящее</b> — на три месяца", ""]
    rows = []
    month = None
    for i in items:
        if i["on_date"].month != month:
            month = i["on_date"].month
            chunk = [x for x in items if x["on_date"].month == month and x["kind"] == "plan"]
            lines.append(f"<b>{MONTHS_NOM[month - 1]}</b>"
                         + (f" — {totals(chunk)}" if chunk else ""))
        late = " ⚠️ дата прошла" if i["on_date"] < today else ""
        lines.append(f"• {item_line(i, today)}{late}")
        if len(rows) < 40:
            rows.append([_btn(f"{i['on_date'].strftime('%d.%m')} {i['title']}"[:40],
                              f"mn_i_{i['id']}")])
    if not items:
        lines.append("Ничего не запланировано.")
    rows.append([_btn("⇦ Мои деньги", "mn_home")])
    import screens
    await screens.show(call, "\n".join(lines)[:4000],
                       reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.regexp(r"^mn_i_\d+$"))
async def item_card(call: CallbackQuery):
    if not config.is_admin(call.from_user.id):
        await call.answer()
        return
    await call.answer()
    item = await get_item(int(call.data.rsplit("_", 1)[1]), call.from_user.id)
    if not item:
        return
    text = item_line(item, await _today())
    if item.get("note"):
        text += f"\n📍 {html.escape(item['note'])}"
    rows = []
    if item["kind"] == "plan":
        rows.append([_btn("✅ Оплачено", f"mn_pay_{item['id']}"),
                     _btn("✏️ Другая сумма", f"mn_payx_{item['id']}")])
    elif item["kind"] == "step":
        rows.append([_btn("✅ Сделано", f"mn_done_{item['id']}")])
    rows.append([_btn("🗑 Удалить", f"mn_del_{item['id']}"), _btn("⇦ Назад", "mn_up")])
    import screens
    await screens.show(call, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.regexp(r"^mn_del_\d+$"))
async def item_delete(call: CallbackQuery):
    if not config.is_admin(call.from_user.id):
        await call.answer()
        return
    await delete_items([int(call.data.rsplit("_", 1)[1])], call.from_user.id)
    await call.answer("Удалено")
    await _upcoming_screen(call)


@router.callback_query(F.data.regexp(r"^mn_done_\d+$"))
async def step_done(call: CallbackQuery):
    if not config.is_admin(call.from_user.id):
        await call.answer()
        return
    await update_item(int(call.data.rsplit("_", 1)[1]), call.from_user.id, status="done")
    await call.answer("Отмечено")
    await _upcoming_screen(call)


@router.callback_query(F.data.regexp(r"^mn_st_-?\d+$"))
async def stats(call: CallbackQuery):
    if not config.is_admin(call.from_user.id):
        await call.answer()
        return
    await call.answer()
    shift = int(call.data.rsplit("_", 1)[1])
    today = await _today()
    first = add_month(today.replace(day=1), shift, 1)
    last = add_month(first, 1, 1) - timedelta(days=1)
    facts = await items_between(call.from_user.id, first, min(last, today) if shift == 0 else last)
    prev = await items_between(call.from_user.id, add_month(first, -1, 1), first - timedelta(days=1))
    lines = [f"📊 <b>Траты: {MONTHS_NOM[first.month - 1].lower()} {first.year}</b>", "",
             f"Всего: <b>{totals(facts)}</b>"]
    if prev:
        lines.append(f"В {MONTHS_IN[first.month - 2 if first.month > 1 else 11]}: {totals(prev)}")
    cats = by_category(facts)
    if cats:
        lines.append("")
        lines += [f"<b>{html.escape(c)}</b> — {' + '.join(fmt_money(v, k) for k, v in per.items())}"
                  for c, per in cats]
    if facts:
        lines += ["", "<b>По дням:</b>"]
        lines += [f"• {f['on_date'].strftime('%d.%m')} {html.escape(f['title'])} — "
                  f"{fmt_money(f['amount'], f['currency'])}" for f in facts[-25:]]
    else:
        lines.append("Трат не записано.")
    rows = [[_btn("◀️", f"mn_st_{shift - 1}")]
            + ([_btn("▶️", f"mn_st_{shift + 1}")] if shift < 0 else []),
            [_btn("⇦ Мои деньги", "mn_home")]]
    import screens
    await screens.show(call, "\n".join(lines)[:4000],
                       reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


# ═════════════════════════ после даты: оплачено? закладываем? ═════════════════════════


def paid_question(i: dict, today: date) -> str:
    return (f"🗓 {day_label(i['on_date'], today)}: <b>{html.escape(i['title'])}</b> — "
            f"{fmt_money(i['amount'], i['currency'])}.\n\nОплатили?")


def paid_kb(item_id: int) -> InlineKeyboardMarkup:
    return _kb([_btn("✅ Да", f"mn_pay_{item_id}"), _btn("✏️ Другая сумма", f"mn_payx_{item_id}")],
               [_btn("❌ Не платила", f"mn_skip_{item_id}")])


def next_date(i: dict) -> date:
    rule = i.get("repeat") or "month"
    if rule == "week":
        return i["on_date"] + timedelta(weeks=1)
    if rule == "year":
        return add_month(i["on_date"], 12)
    return add_month(i["on_date"], 1)


async def _settle(target, owner_id: int, item: dict, paid_amount=None):
    """Отметить план: оплачен (трата в статистику) или нет — и спросить про
    следующий месяц. Серия «каждый месяц» закладывается сама."""
    if paid_amount is not None:
        await update_item(item["id"], owner_id, status="paid", asked_on=date.today())
        await add_item(owner_id, {"kind": "fact", "title": item["title"],
                                  "category": item["category"], "amount": paid_amount,
                                  "currency": item["currency"],
                                  "on_date": min(item["on_date"], await _today())})
        head = f"✅ Записала: {html.escape(item['title'])} — {fmt_money(paid_amount, item['currency'])}."
    else:
        await update_item(item["id"], owner_id, status="skipped", asked_on=date.today())
        head = f"Записала, что «{html.escape(item['title'])}» не оплачено."
    if item.get("event_id"):
        await target.answer(head)
        return
    nxt = next_date(item)
    if item.get("repeat"):
        await add_item(owner_id, {**item, "on_date": nxt, "event_id": None})
        await target.answer(f"{head}\nСледующий раз уже заложен: {day_label(nxt)} — "
                            f"{fmt_money(item['amount'], item['currency'])}.")
        return
    word = {"week": "на следующей неделе"}.get(item.get("repeat") or "", "в следующем месяце")
    await target.answer(
        f"{head}\n\n{word.capitalize()} закладываем «{html.escape(item['title'])}» — "
        f"{day_label(nxt)}, {fmt_money(item['amount'], item['currency'])}?",
        reply_markup=_kb([_btn("✅ Да", f"mn_nx_{item['id']}_y"),
                          _btn("🔁 Каждый месяц", f"mn_nx_{item['id']}_m")],
                         [_btn("Нет", f"mn_nx_{item['id']}_n")]))


@router.callback_query(F.data.regexp(r"^mn_pay_\d+$"))
async def pay(call: CallbackQuery):
    if not config.is_admin(call.from_user.id):
        await call.answer()
        return
    await call.answer()
    item = await get_item(int(call.data.rsplit("_", 1)[1]), call.from_user.id)
    if not item or item["status"] != "open":
        return
    await _settle(call.message, call.from_user.id, item, float(item["amount"] or 0))


@router.callback_query(F.data.regexp(r"^mn_skip_\d+$"))
async def skip(call: CallbackQuery):
    if not config.is_admin(call.from_user.id):
        await call.answer()
        return
    await call.answer()
    item = await get_item(int(call.data.rsplit("_", 1)[1]), call.from_user.id)
    if not item or item["status"] != "open":
        return
    await _settle(call.message, call.from_user.id, item)


@router.callback_query(F.data.regexp(r"^mn_payx_\d+$"))
async def pay_other(call: CallbackQuery, state: FSMContext):
    if not config.is_admin(call.from_user.id):
        await call.answer()
        return
    await call.answer()
    await state.set_state(Money.amount)
    await state.update_data(pay_item=int(call.data.rsplit("_", 1)[1]))
    await call.message.answer("Сколько заплатили? Например: 38500")


@router.message(Money.amount, F.text & ~F.text.startswith("/"))
async def pay_other_amount(message: Message, state: FSMContext):
    amount, _, _ = pick_amount(message.text)
    if not amount:
        await message.answer("Не вижу суммы. Напишите числом: 38500")
        return
    item = await get_item((await state.get_data()).get("pay_item") or 0, message.from_user.id)
    await state.set_state(Money.input)
    if item and item["status"] == "open":
        await _settle(message, message.from_user.id, item, amount)


@router.callback_query(F.data.regexp(r"^mn_nx_\d+_[ymn]$"))
async def next_month(call: CallbackQuery):
    if not config.is_admin(call.from_user.id):
        await call.answer()
        return
    await call.answer()
    _, _, item_id, answer = call.data.split("_")
    item = await get_item(int(item_id), call.from_user.id)
    if not item:
        return
    if answer == "n":
        await call.message.edit_text("Хорошо, дальше не закладываю.")
        return
    nxt = next_date(item)
    await add_item(call.from_user.id, {**item, "on_date": nxt, "event_id": None,
                                       "repeat": "month" if answer == "m" else None})
    tail = " Дальше — каждый месяц сам." if answer == "m" else ""
    await call.message.edit_text(f"🗓 Заложила: {day_label(nxt)} · {html.escape(item['title'])} — "
                                 f"{fmt_money(item['amount'], item['currency'])}.{tail}")


async def due_questions(owner_id: int, today: date) -> list:
    """Планы, дата которых прошла, а про оплату ещё не спрашивали"""
    items = await items_between(owner_id, today - timedelta(days=60), today - timedelta(days=1),
                                ("plan",), "open")
    return [i for i in items if not i.get("asked_on")]


async def due_reminders(owner_id: int, today: date) -> list:
    """Завтрашние платежи и этапы — напомнить накануне, один раз"""
    tomorrow = today + timedelta(days=1)
    items = await items_between(owner_id, tomorrow, tomorrow, ("plan", "step"), "open")
    return [i for i in items if i.get("notified_on") != today]


# ═════════════════════════ утренняя сводка в 7:00 ═════════════════════════
# Владелица: «напоминания на месяц с плановым бюджетом каждое первое
# число. напоминание на неделю в понедельник. напоминание в 7 утра на
# текущий день». Одно сообщение, а не три: первое число, выпавшее на
# понедельник, иначе будило бы тремя подряд.

MORNING_HOUR = 7
DAY_KEY, WEEK_KEY, MONTH_KEY = "money_day_sent", "money_week_sent", "money_month_sent"


async def _now():
    import digest
    return await digest._local_now()


def _block(head: str, items: list, today: date, with_total: bool = True) -> list:
    pay = [i for i in items if i["kind"] == "plan"]
    title = f"{head}: {totals(pay)}" if with_total and pay else head
    return [f"<b>{title}</b>"] + ["• " + item_line(i, today) for i in items]


async def morning_text(owner_id: int, today: date, month: bool, week: bool) -> str:
    parts = []
    if month:
        last = add_month(today, 1, 1) - timedelta(days=1)
        items = await items_between(owner_id, today, last, ("plan", "step"), "open")
        if items:
            parts.append(_block(f"📅 {MONTHS_NOM[today.month - 1]} — плановый бюджет",
                                items, today))
        else:
            parts.append([f"<b>📅 {MONTHS_NOM[today.month - 1]}</b>",
                          "Платежей на месяц не запланировано."])
        prev_first = add_month(today, -1, 1)
        spent = await items_between(owner_id, prev_first, today - timedelta(days=1))
        if spent:
            parts[-1].append(f"В {MONTHS_IN[prev_first.month - 1]} потрачено: {totals(spent)}")
    if week:
        sunday = today + timedelta(days=6 - today.weekday())
        items = await items_between(owner_id, today, sunday, ("plan", "step"), "open")
        if items:
            parts.append(_block(f"🗓 Неделя {today.day}–{sunday.day} "
                                f"{MONTHS[sunday.month - 1]}", items, today))
        elif not month:
            parts.append(["<b>🗓 На этой неделе платежей нет</b>"])
    items = await items_between(owner_id, today, today, ("plan", "step"), "open")
    if items:
        parts.append(_block("☀️ Сегодня", items, today))
    if not parts:
        return ""
    return "\n\n".join("\n".join(p) for p in parts)


async def morning(bot: Bot, owner: int, now) -> bool:
    """В 7 утра по часам владелицы — один раз в день. Пропущенное утро
    (бот перезапускался) догоняется до полудня, позже уже не к месту."""
    today = now.date()
    if not (MORNING_HOUR <= now.hour < 12):
        return False
    if await database.get_setting(DAY_KEY) == today.isoformat():
        return False
    month = today.day == 1 and await database.get_setting(MONTH_KEY) != today.strftime("%Y-%m")
    week_stamp = f"{today.isocalendar()[0]}-{today.isocalendar()[1]}"
    week = today.weekday() == 0 and await database.get_setting(WEEK_KEY) != week_stamp
    text = await morning_text(owner, today, month, week)
    if text:
        try:
            await bot.send_message(owner, text, reply_markup=_kb([_btn("💸 Мои деньги", "mn_home")]))
        except Exception as e:
            logging.warning(f"Деньги: утренняя сводка не ушла — {e}")
            return False
    await database.set_setting(DAY_KEY, today.isoformat())
    if month:
        await database.set_setting(MONTH_KEY, today.strftime("%Y-%m"))
    if week:
        await database.set_setting(WEEK_KEY, week_stamp)
    return bool(text)


async def check(bot: Bot) -> str:
    owner = config.ADMIN_ID
    if not owner:
        return "владелец не задан"
    now = await _now()
    today = now.date()
    # Сводка в 7:00 — личная и ожидаемая, её не держим до выпуска канала
    # (он выходит около восьми). Остальное — после него, как раньше.
    sent = int(await morning(bot, owner, now))
    import digest
    if await digest.night_hold():
        return f"отправлено {sent}"
    for i in await due_reminders(owner, today):
        money = f" — <b>{fmt_money(i['amount'], i['currency'])}</b>" if i.get("amount") else ""
        text = f"⏰ <b>Завтра</b>: {html.escape(i['title'])}{money}"
        if i.get("event_id"):
            ev, _ = await get_event(i["event_id"], owner)
            if ev:
                text += f"\n🎨 {html.escape(ev['title'])}"
                if ev.get("address") and not i.get("note"):
                    text += f"\n🏠 {html.escape(ev['address'])}"
        if i.get("note"):
            text += f"\n📍 {html.escape(i['note'])}"
        try:
            await bot.send_message(owner, text)
            await update_item(i["id"], owner, notified_on=today)
            sent += 1
        except Exception as e:
            logging.warning(f"Деньги: напоминание не ушло — {e}")
    for i in await due_questions(owner, today):
        try:
            await bot.send_message(owner, paid_question(i, today), reply_markup=paid_kb(i["id"]))
            await update_item(i["id"], owner, asked_on=today)
            sent += 1
        except Exception as e:
            logging.warning(f"Деньги: вопрос не ушёл — {e}")
    return f"отправлено {sent}"


async def scheduler(bot: Bot):
    """Каждые 10 минут, чтобы утренняя сводка пришла около 7:00, а не
    «где-то в восьмом часу». Ночью молчит — как «График платежей»;
    напоминания и вопросы отмечаются в базе и дважды не уходят."""
    await asyncio.sleep(240)
    while True:
        try:
            await check(bot)
        except Exception as e:
            logging.error(f"Деньги: обход не прошёл — {e}")
        await asyncio.sleep(600)
