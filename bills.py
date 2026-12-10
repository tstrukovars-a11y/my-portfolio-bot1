# bills.py — график платежей: что списывается, когда и сколько.
#
# Хостинг, домены, подписки приходят по одному и в разные дни. Каждое
# списание по отдельности мелкое, и в выписке их не отличить от покупок.
# Вместе они — вся постоянная стоимость дела, и видеть её надо до того,
# как деньги кончились, а не после.
#
# Два напоминания, и оба в личку, не в канал:
#   • первого числа — что предстоит в этом месяце и сколько всего;
#   • за день до платежа — одно, то самое.
#
# Валюты не складываем в одну. Пересчёт по курсу дня дал бы цифру,
# которой не будет ни в одной выписке: карта считает по своему курсу и
# в день списания. Поэтому итог по каждой валюте отдельно.
import calendar
import asyncio
import html
import logging
import re

from aiogram import Router, F, Bot
from aiogram.types import (CallbackQuery, Message, InlineKeyboardMarkup,
                           InlineKeyboardButton)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State

import config
import screens
import database

router = Router()

MONTH_KEY = "bills_month_notified"   # за какой месяц уже была сводка

SIGNS = {"USD": "$", "EUR": "€", "ILS": "₪", "RUB": "₽", "GBP": "£"}

MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля",
          "августа", "сентября", "октября", "ноября", "декабря"]

# «15 ноября» и «в ноябре» — разные падежи. Одним списком выходило
# «Платежи в декабря».
MONTHS_IN = ["январе", "феврале", "марте", "апреле", "мае", "июне",
             "июле", "августе", "сентябре", "октябре", "ноябре",
             "декабре"]

# То, что уже известно из счетов и покупок. Суммы и дни — черновые:
# счёт Render меняется от месяца к месяцу, а дату списания знает только
# выписка. Поэтому каждая строка помечена и правится кнопкой.
SEED = [
    ("Render — хостинг ботов", 35.62, "USD", "month", 6,
     "за ноябрь списали 6 декабря: серверы $29.05, база $6.30, диск $0.27"),
    ("Apple Developer Program", 99.00, "USD", "year", 1,
     "проверьте месяц списания"),
    ("Домен tatianamalakhov.com", 11.00, "USD", "year", 15,
     "куплен в ноябре — проверьте дату и сумму"),
]
SEED_KEY = "bills_seeded"

ASK_TITLE = ("✍️ <b>За что платите?</b>\n\n"
             "Коротко, одной строкой: <i>Render — хостинг</i>, "
             "<i>Домен</i>, <i>Подписка на почту</i>.")

ASK_AMOUNT = ("💰 <b>Сколько и в какой валюте?</b>\n\n"
              "Одной строкой: <code>34.55 usd</code>, <code>120 ils</code>, "
              "<code>990 rub</code>.")

AMOUNT_RE = re.compile(r"^\s*([0-9]+(?:[.,][0-9]{1,2})?)\s*"
                       r"([a-zA-Zа-яА-Я$€₪₽£]{0,4})\s*$")

CURRENCY_BY_SIGN = {"$": "USD", "€": "EUR", "₪": "ILS", "₽": "RUB",
                    "£": "GBP", "шек": "ILS", "руб": "RUB", "дол": "USD",
                    "евро": "EUR"}


class NewBill(StatesGroup):
    title = State()
    amount = State()


def money(amount, currency: str) -> str:
    """«$34.55» — знак там, где он принят, иначе код после суммы"""
    value = float(amount or 0)
    shown = f"{value:,.2f}".replace(",", " ").replace(".00", "")
    sign = SIGNS.get((currency or "").upper())
    return f"{sign}{shown}" if sign else f"{shown} {currency}"


async def _now():
    import digest
    return await digest._local_now()


def _due_this_month(bill: dict, month: int) -> bool:
    """Платится ли в этом месяце: месячные — всегда, годовые — в свой"""
    if bill.get("period") == "year":
        return int(bill.get("month") or 0) == month
    return True


def _day_in(bill: dict, year: int, month: int) -> int:
    """День списания с поправкой на короткий месяц"""
    last = calendar.monthrange(year, month)[1]
    return min(int(bill.get("day") or 1), last)


def totals(bills: list) -> dict:
    out = {}
    for bill in bills:
        code = (bill.get("currency") or "USD").upper()
        out[code] = out.get(code, 0) + float(bill.get("amount") or 0)
    return out


async def _seed_once():
    """Первый заход заполняет список известным — чтобы не набирать руками"""
    if await database.get_setting(SEED_KEY):
        return
    await database.set_setting(SEED_KEY, "1")
    for title, amount, currency, period, day, note in SEED:
        month = 11 if period == "year" else None
        await database.bill_add(title, amount, currency, period, day,
                                month, note)


# ───────────────────────── экраны ─────────────────────────

async def schedule_text() -> str:
    """График целиком: месячные, годовые, итог по валютам"""
    bills = await database.bills_all()
    if not bills:
        return ("💳 <b>График платежей</b>\n\n<i>пусто</i>\n\n"
                "Добавьте первый — кнопкой ниже.")

    now = await _now()
    monthly = [b for b in bills if b.get("period") != "year"]
    yearly = [b for b in bills if b.get("period") == "year"]

    lines = ["💳 <b>График платежей</b>", ""]
    if monthly:
        lines.append("<b>Каждый месяц</b>")
        for bill in monthly:
            lines.append(f"{bill['day']} числа · "
                         f"{html.escape(bill['title'])} — "
                         f"<b>{money(bill['amount'], bill['currency'])}</b>")
        lines.append("")
    if yearly:
        lines.append("<b>Раз в год</b>")
        for bill in yearly:
            when = (f"{bill['day']} {MONTHS[int(bill['month']) - 1]}"
                    if bill.get("month") else f"{bill['day']} числа")
            lines.append(f"{when} · {html.escape(bill['title'])} — "
                         f"<b>{money(bill['amount'], bill['currency'])}</b>")
        lines.append("")

    if monthly:
        amounts = ", ".join(money(v, k) for k, v in totals(monthly).items())
        lines.append(f"В месяц: <b>{amounts}</b>")
    if yearly:
        amounts = ", ".join(money(v, k) for k, v in totals(yearly).items())
        lines.append(f"В год сверху: <b>{amounts}</b>")

    # Год целиком — та цифра, которую стоит знать перед решением,
    # продолжать или заморозить.
    per_year = {}
    for bill in bills:
        code = (bill.get("currency") or "USD").upper()
        value = float(bill.get("amount") or 0)
        per_year[code] = per_year.get(code, 0) + (
            value if bill.get("period") == "year" else value * 12)
    lines.append("Всё за год: <b>"
                 + ", ".join(money(v, k) for k, v in per_year.items())
                 + "</b>")

    soon = await due_tomorrow(now)
    if soon:
        lines.append("")
        lines.append("⚠️ <b>Завтра:</b> "
                     + ", ".join(html.escape(b["title"]) for b in soon))
    return "\n".join(lines)


def _rows(pairs) -> list:
    return [[InlineKeyboardButton(text=t, callback_data=d)] for t, d in pairs]


async def home_kb() -> InlineKeyboardMarkup:
    bills = await database.bills_all(only_active=False)
    rows = [[InlineKeyboardButton(text="➕ Добавить платёж",
                                  callback_data="bill_new")]]
    for bill in bills:
        mark = "" if bill.get("active") else "⏸ "
        rows.append([InlineKeyboardButton(
            text=f"{mark}{bill['title'][:28]} · "
                 f"{money(bill['amount'], bill['currency'])}",
            callback_data=f"bill_one_{bill['id']}")])
    rows.append([InlineKeyboardButton(text="⇦ Назад",
                                      callback_data="own_menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _allowed(call: CallbackQuery) -> bool:
    if config.is_admin(call.from_user.id):
        return True
    await call.answer()
    return False


@router.message(F.text.regexp(r"^/(платежи|bills)\b"))
async def bills_command(message: Message):
    if not config.is_admin(message.from_user.id):
        return
    await _seed_once()
    await message.answer(await schedule_text(), reply_markup=await home_kb())


@router.callback_query(F.data == "bill_home")
async def open_home(call: CallbackQuery):
    if not await _allowed(call):
        return
    await call.answer()
    await _seed_once()
    await screens.show(call, await schedule_text(),
                              reply_markup=await home_kb())


@router.callback_query(F.data.startswith("bill_one_"))
async def one_bill(call: CallbackQuery):
    if not await _allowed(call):
        return
    await call.answer()
    bill = await database.bill_one(int(call.data.rsplit("_", 1)[1]))
    if not bill:
        await screens.show(call, "Платежа нет.", reply_markup=await home_kb())
        return
    when = (f"{bill['day']} {MONTHS[int(bill['month']) - 1]}"
            if bill.get("period") == "year" and bill.get("month")
            else f"{bill['day']} числа каждого месяца")
    lines = [f"💳 <b>{html.escape(bill['title'])}</b>",
             f"{money(bill['amount'], bill['currency'])} · {when}"]
    if bill.get("note"):
        lines.append(f"<i>{html.escape(bill['note'])}</i>")
    if not bill.get("active"):
        lines.append("<i>напоминания отключены</i>")
    kb = _rows([
        ("✍️ Изменить сумму", f"bill_amt_{bill['id']}"),
        ("📅 Изменить день", f"bill_day_{bill['id']}"),
        ("▶️ Включить напоминания" if not bill.get("active")
         else "⏸ Отключить напоминания", f"bill_mute_{bill['id']}"),
        ("🗑 Удалить", f"bill_del_{bill['id']}"),
    ])
    kb.append([InlineKeyboardButton(text="⇦ К графику",
                                    callback_data="bill_home")])
    await screens.show(call, "\n".join(lines),
                              reply_markup=InlineKeyboardMarkup(inline_keyboard=kb))


# ───────────────────────── добавление и правка ─────────────────────────

@router.callback_query(F.data == "bill_new")
async def start_new(call: CallbackQuery, state: FSMContext):
    if not await _allowed(call):
        return
    await call.answer()
    await state.set_state(NewBill.title)
    await screens.show(call, ASK_TITLE)


@router.message(NewBill.title)
async def take_title(message: Message, state: FSMContext):
    if not config.is_admin(message.from_user.id):
        return
    title = (message.text or "").strip()
    if not title:
        await message.answer("Пусто — напишите название.")
        return
    await state.update_data(bill_title=title[:80])
    await state.set_state(NewBill.amount)
    await message.answer(ASK_AMOUNT)


def parse_amount(text: str):
    """(сумма, валюта) из «34.55 usd». None — не разобралось."""
    found = AMOUNT_RE.match(text or "")
    if not found:
        return None
    amount = float(found.group(1).replace(",", "."))
    raw = (found.group(2) or "").strip().lower()
    if not raw:
        return amount, "USD"
    if raw.upper() in SIGNS:
        return amount, raw.upper()
    for key, code in CURRENCY_BY_SIGN.items():
        if raw.startswith(key):
            return amount, code
    return amount, raw.upper()[:4]


@router.message(NewBill.amount)
async def take_amount(message: Message, state: FSMContext):
    if not config.is_admin(message.from_user.id):
        return
    got = parse_amount(message.text or "")
    if not got:
        await message.answer("Не разобрала. Нужно так: <code>34.55 usd</code>")
        return
    amount, currency = got
    data = await state.get_data()
    await state.clear()
    editing = data.get("bill_edit")
    if editing:
        await database.bill_update(int(editing), amount=amount,
                                   currency=currency)
        await message.answer(f"✅ Теперь {money(amount, currency)}.",
                             reply_markup=await home_kb())
        return
    bill_id = await database.bill_add(data.get("bill_title", "Платёж"),
                                      amount, currency, "month", 1)
    await message.answer(
        f"✅ Записала: {html.escape(data.get('bill_title', ''))} — "
        f"{money(amount, currency)}.\n\nТеперь выберите день и как часто.",
        reply_markup=_period_kb(bill_id))


def _period_kb(bill_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔁 Каждый месяц",
                              callback_data=f"bill_per_month_{bill_id}")],
        [InlineKeyboardButton(text="📆 Раз в год",
                              callback_data=f"bill_per_year_{bill_id}")]])


def _day_kb(bill_id: int) -> InlineKeyboardMarkup:
    rows, line = [], []
    for day in (1, 5, 10, 15, 20, 25, 28):
        line.append(InlineKeyboardButton(text=str(day),
                                         callback_data=f"bill_setday_{day}_{bill_id}"))
        if len(line) == 4:
            rows.append(line)
            line = []
    if line:
        rows.append(line)
    rows.append([InlineKeyboardButton(text="⇦ К графику",
                                      callback_data="bill_home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _month_kb(bill_id: int) -> InlineKeyboardMarkup:
    rows, line = [], []
    for i, name in enumerate(MONTHS, 1):
        line.append(InlineKeyboardButton(
            text=name[:3], callback_data=f"bill_setmon_{i}_{bill_id}"))
        if len(line) == 4:
            rows.append(line)
            line = []
    if line:
        rows.append(line)
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.startswith("bill_per_"))
async def set_period(call: CallbackQuery):
    if not await _allowed(call):
        return
    await call.answer()
    _, _, period, bill_id = call.data.split("_", 3)
    await database.bill_update(int(bill_id), period=period)
    if period == "year":
        await screens.show(call, "📆 В каком месяце списывается?",
                                  reply_markup=_month_kb(int(bill_id)))
    else:
        await screens.show(call, "📅 Какого числа?",
                                  reply_markup=_day_kb(int(bill_id)))


@router.callback_query(F.data.startswith("bill_setmon_"))
async def set_month(call: CallbackQuery):
    if not await _allowed(call):
        return
    await call.answer()
    _, _, month, bill_id = call.data.split("_", 3)
    await database.bill_update(int(bill_id), month=int(month))
    await screens.show(call, "📅 Какого числа?",
                              reply_markup=_day_kb(int(bill_id)))


@router.callback_query(F.data.startswith("bill_setday_"))
async def set_day(call: CallbackQuery):
    if not await _allowed(call):
        return
    await call.answer("Записала")
    _, _, day, bill_id = call.data.split("_", 3)
    await database.bill_update(int(bill_id), day=int(day))
    await screens.show(call, await schedule_text(),
                              reply_markup=await home_kb())


@router.callback_query(F.data.startswith("bill_day_"))
async def change_day(call: CallbackQuery):
    if not await _allowed(call):
        return
    await call.answer()
    bill_id = int(call.data.rsplit("_", 1)[1])
    await screens.show(call, "📅 Какого числа?", reply_markup=_day_kb(bill_id))


@router.callback_query(F.data.startswith("bill_amt_"))
async def change_amount(call: CallbackQuery, state: FSMContext):
    if not await _allowed(call):
        return
    await call.answer()
    await state.set_state(NewBill.amount)
    await state.update_data(bill_edit=int(call.data.rsplit("_", 1)[1]))
    await screens.show(call, ASK_AMOUNT)


@router.callback_query(F.data.startswith("bill_mute_"))
async def mute(call: CallbackQuery):
    if not await _allowed(call):
        return
    bill_id = int(call.data.rsplit("_", 1)[1])
    bill = await database.bill_one(bill_id) or {}
    await database.bill_update(bill_id, active=not bill.get("active"))
    await call.answer("Готово")
    await screens.show(call, 
        f"{html.escape(bill.get('title', ''))} — "
        + ("напоминания включены." if not bill.get("active")
           else "напоминания отключены. Платёж остаётся в графике."),
        reply_markup=await home_kb())


@router.callback_query(F.data.startswith("bill_del_"))
async def delete_ask(call: CallbackQuery):
    if not await _allowed(call):
        return
    await call.answer()
    bill_id = int(call.data.rsplit("_", 1)[1])
    bill = await database.bill_one(bill_id) or {}
    await screens.show(call, 
        f"🗑 Удалить «{html.escape(bill.get('title', ''))}» из графика?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🗑 Да, удалить",
                                  callback_data=f"bill_delyes_{bill_id}")],
            [InlineKeyboardButton(text="⇦ Нет",
                                  callback_data="bill_home")]]))


@router.callback_query(F.data.startswith("bill_delyes_"))
async def delete_do(call: CallbackQuery):
    if not await _allowed(call):
        return
    await database.bill_delete(int(call.data.rsplit("_", 1)[1]))
    await call.answer("Удалено")
    await screens.show(call, await schedule_text(),
                              reply_markup=await home_kb())


# ───────────────────────── напоминания ─────────────────────────

async def due_tomorrow(now=None) -> list:
    """Что списывается завтра"""
    now = now or await _now()
    from datetime import timedelta
    day_after = now + timedelta(days=1)
    out = []
    for bill in await database.bills_all():
        if not _due_this_month(bill, day_after.month):
            continue
        if _day_in(bill, day_after.year, day_after.month) == day_after.day:
            out.append(bill)
    return out


async def month_text(now=None) -> str:
    """Сводка на месяц — первого числа"""
    now = now or await _now()
    bills = [b for b in await database.bills_all()
             if _due_this_month(b, now.month)]
    head = f"💳 <b>Платежи в {MONTHS_IN[now.month - 1]}</b>"
    if not bills:
        return f"{head}\n\nНичего не списывается."
    lines = [head, ""]
    for bill in sorted(bills, key=lambda b: _day_in(b, now.year, now.month)):
        lines.append(f"{_day_in(bill, now.year, now.month)} числа · "
                     f"{html.escape(bill['title'])} — "
                     f"<b>{money(bill['amount'], bill['currency'])}</b>")
    lines.append("")
    lines.append("Итого: <b>"
                 + ", ".join(money(v, k) for k, v in totals(bills).items())
                 + "</b>")
    return "\n".join(lines)


async def check(bot: Bot) -> str:
    """Оба напоминания. Каждое уходит один раз — отметка в базе."""
    if not config.ADMIN_ID:
        return "владелец не задан"
    now = await _now()
    sent = []

    # Сводка первого числа.
    stamp = now.strftime("%Y-%m")
    if now.day == 1 and await database.get_setting(MONTH_KEY) != stamp:
        try:
            await bot.send_message(config.ADMIN_ID, await month_text(now))
            await database.set_setting(MONTH_KEY, stamp)
            sent.append("сводка за месяц")
        except Exception as e:
            logging.warning(f"Платежи: сводка не ушла — {e}")

    # За день до каждого платежа.
    today = now.date()
    for bill in await due_tomorrow(now):
        if bill.get("notified_on") == today:
            continue
        text = (f"⏰ <b>Завтра платёж</b>\n\n"
                f"{html.escape(bill['title'])} — "
                f"<b>{money(bill['amount'], bill['currency'])}</b>")
        if bill.get("note"):
            text += f"\n\n<i>{html.escape(bill['note'])}</i>"
        try:
            await bot.send_message(config.ADMIN_ID, text)
            await database.bill_update(bill["id"], notified_on=today)
            sent.append(bill["title"])
        except Exception as e:
            logging.warning(f"Платежи: напоминание не ушло — {e}")

    return ", ".join(sent) if sent else "напоминать нечего"


async def scheduler(bot: Bot):
    """Раз в час. Ночью молчим — списание всё равно не отменить в три утра.

    Напоминание не теряется: пока оно не отмечено отправленным, оно
    уйдёт первым же обходом после утра.
    """
    await asyncio.sleep(180)
    while True:
        try:
            import digest
            if not await digest.night_hold():
                await check(bot)
        except Exception as e:
            logging.error(f"Платежи: обход не прошёл — {e}")
        await asyncio.sleep(3600)
