# wishlist.py — ёлка желаний: свой бот, своя ёлка у каждого.
#
# Хозяйка выбирает в магазинах то, что хочет в подарок, и вешает на
# ёлку шариками. Ссылку на ёлку ставит в сторис. Друг открывает её,
# видит шарики, выбирает один — и дальше всё, что ему нужно, у него
# перед глазами: ссылка в магазин, кому, куда, какой телефон указать.
#
# ЧЕГО БОТ НЕ ДЕЛАЕТ, И ПОЧЕМУ.
#
# Не платит за товар и не держит деньги. Оплатить заказ на Озоне за
# другого человека бот не может, а принимать чужие деньги на свой счёт
# значит становиться посредником в платежах — с договорами и
# отчётностью. Поэтому покупку делает сам дарящий, в магазине, а сбор
# «скинуться» идёт на ссылку хозяйки ёлки (Т-банк «Сбор», Сбер
# «Копилка», перевод по СБП) — мимо бота и мимо владелицы сервиса.
#
# Не видит, что оплата прошла. Магазин боту не сообщает. «Оплачено» —
# это отметка дарящего, «собрано N» — сумма отметок скинувшихся. Так и
# сказано на экране: шкала — это обещания людей, а не выписка банка.
#
# Адрес в ссылку магазина не подставить: ни Озон, ни Вайлдберриз не
# принимают его снаружи. Поэтому адрес, имя получателя и телефон
# показываются дарящему готовыми к копированию — но только после того,
# как он нажал «Подарю это». Ёлку видит любой, у кого есть ссылка, а
# адрес — только тот, кто взялся дарить.
#
# БРОНЬ. Два человека не должны купить одно и то же. Нажал «Подарю» —
# шарик занят для остальных. Не отметил оплату за двое суток — бронь
# снимается сама, и шарик снова свободен: иначе забытая бронь навсегда
# убирает подарок с ёлки.
import asyncio
import html
import json
import logging
import os
import re
import secrets

from aiogram import Router, F, Bot
from aiogram.types import (Message, CallbackQuery, InlineKeyboardMarkup,
                           InlineKeyboardButton, WebAppInfo,
                           ReplyKeyboardMarkup, KeyboardButton,
                           ReplyKeyboardRemove)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

import database

router = Router()

BOT = {"bot": None, "username": ""}

HOLD_HOURS = 48            # сколько живёт бронь без отметки об оплате
MAX_ITEMS = 40             # больше шариков на ёлке не разглядеть
MAX_CHIP = 1_000_000       # больше за раз не скидываются; защита от опечатки
PAGE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "wish_tree.html")

FREE, HELD, DONE = "free", "held", "done"
GIFT, CHIP = "gift", "chip"


def attach(bot: Bot, username: str):
    BOT["bot"], BOT["username"] = bot, username or ""


def _base() -> str:
    return os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")


def tree_link(slug: str) -> str:
    """Ссылка для сторис. Ведёт в бота, а не на страницу: так человек
    попадает в Телеграм, где ёлка открывается со всеми кнопками."""
    return f"https://t.me/{BOT['username']}?start=t{slug}" if BOT["username"] else ""


def app_url(slug: str) -> str:
    base = _base()
    return f"{base}/wish?t={slug}" if base.startswith("https://") else ""


def rub(n) -> str:
    return f"{int(n or 0):,}".replace(",", " ") + " ₽"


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
        CREATE TABLE IF NOT EXISTS {S}.wish_trees (
            id SERIAL PRIMARY KEY,
            slug TEXT UNIQUE NOT NULL,
            owner_id BIGINT UNIQUE NOT NULL,
            owner_name TEXT,
            recipient TEXT,
            phone TEXT,
            address TEXT,
            collect_url TEXT,
            created_at TIMESTAMP DEFAULT NOW())""")
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {S}.wish_items (
            id SERIAL PRIMARY KEY,
            tree_id INT NOT NULL,
            title TEXT NOT NULL,
            url TEXT,
            price INT DEFAULT 0,
            mode TEXT DEFAULT 'gift',
            status TEXT DEFAULT 'free',
            giver_id BIGINT,
            giver_name TEXT,
            reserved_at TIMESTAMP,
            done_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT NOW())""")
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {S}.wish_chips (
            id SERIAL PRIMARY KEY,
            item_id INT NOT NULL,
            user_id BIGINT,
            name TEXT,
            amount INT NOT NULL,
            created_at TIMESTAMP DEFAULT NOW())""")


async def _one(sql, *args):
    pool = await database.get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(sql, *args)
    return dict(row) if row else None


async def _all(sql, *args):
    pool = await database.get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(sql, *args)
    return [dict(r) for r in rows]


async def _run(sql, *args):
    pool = await database.get_pool()
    async with pool.acquire() as conn:
        return await conn.execute(sql, *args)


async def tree_by_owner(owner_id: int):
    return await _one(f"SELECT * FROM {S}.wish_trees WHERE owner_id=$1", owner_id)


async def tree_by_slug(slug: str):
    return await _one(f"SELECT * FROM {S}.wish_trees WHERE slug=$1", slug)


async def create_tree(owner_id: int, name: str) -> dict:
    """Ёлка одна на человека. Адрес ёлки случайный, а не номер по
    порядку: по номерам чужие ёлки перебирались бы подряд."""
    have = await tree_by_owner(owner_id)
    if have:
        return have
    slug = secrets.token_urlsafe(6).replace("-", "a").replace("_", "b")
    return await _one(
        f"""INSERT INTO {S}.wish_trees (slug, owner_id, owner_name, recipient)
            VALUES ($1, $2, $3, $3) RETURNING *""", slug, owner_id, name)


TREE_FIELDS = ("recipient", "phone", "address", "collect_url", "owner_name")


async def update_tree(tree_id: int, field: str, value: str):
    if field not in TREE_FIELDS:
        raise ValueError(field)
    await _run(f"UPDATE {S}.wish_trees SET {field}=$1 WHERE id=$2",
               value, tree_id)


async def items(tree_id: int) -> list:
    return await _all(
        f"""SELECT i.*, COALESCE(SUM(c.amount), 0)::INT AS collected
            FROM {S}.wish_items i
            LEFT JOIN {S}.wish_chips c ON c.item_id = i.id
            WHERE i.tree_id=$1 GROUP BY i.id ORDER BY i.id""", tree_id)


async def item(item_id: int):
    return await _one(
        f"""SELECT i.*, COALESCE(SUM(c.amount), 0)::INT AS collected,
                   t.owner_id, t.slug, t.recipient, t.phone, t.address,
                   t.collect_url
            FROM {S}.wish_items i
            JOIN {S}.wish_trees t ON t.id = i.tree_id
            LEFT JOIN {S}.wish_chips c ON c.item_id = i.id
            WHERE i.id=$1 GROUP BY i.id, t.id""", item_id)


async def add_item(tree_id: int, title: str, url: str, price: int,
                   mode: str) -> int:
    row = await _one(
        f"""INSERT INTO {S}.wish_items (tree_id, title, url, price, mode)
            VALUES ($1, $2, $3, $4, $5) RETURNING id""",
        tree_id, title, url, price, mode)
    return row["id"]


async def delete_item(item_id: int, owner_id: int) -> bool:
    result = await _run(
        f"""DELETE FROM {S}.wish_items i USING {S}.wish_trees t
            WHERE i.id=$1 AND i.tree_id=t.id AND t.owner_id=$2""",
        item_id, owner_id)
    return result.endswith("1")


async def reserve(item_id: int, user_id: int, name: str) -> str:
    """Пусто — бронь взята. Иначе причина.

    Одним запросом с условием «свободен»: двое, нажавшие одновременно,
    не получат один шарик на двоих — второй увидит, что занято.
    """
    it = await item(item_id)
    if not it:
        return "нет такого желания"
    if it["owner_id"] == user_id:
        return "это ваша ёлка"
    if it["mode"] != GIFT:
        return "на это желание скидываются"
    result = await _run(
        f"""UPDATE {S}.wish_items SET status='held', giver_id=$2,
                giver_name=$3, reserved_at=NOW()
            WHERE id=$1 AND status='free'""", item_id, user_id, name)
    if result.endswith("1"):
        return ""
    fresh = await item(item_id)
    if fresh and fresh["status"] == HELD and fresh["giver_id"] == user_id:
        return ""
    return "это уже кто-то дарит"


async def cancel(item_id: int, user_id: int) -> bool:
    """Снять бронь: сам дарящий или хозяйка ёлки."""
    it = await item(item_id)
    if not it or it["status"] != HELD:
        return False
    if user_id not in (it["giver_id"], it["owner_id"]):
        return False
    await _run(f"""UPDATE {S}.wish_items SET status='free', giver_id=NULL,
                       giver_name=NULL, reserved_at=NULL WHERE id=$1""", item_id)
    return True


async def mark_paid(item_id: int, user_id: int) -> bool:
    result = await _run(
        f"""UPDATE {S}.wish_items SET status='done', done_at=NOW()
            WHERE id=$1 AND status='held' AND giver_id=$2""", item_id, user_id)
    return result.endswith("1")


async def chip(item_id: int, user_id: int, name: str, amount: int):
    """(собрано, цена) после взноса. None — взнос не принят."""
    it = await item(item_id)
    if not it or it["mode"] != CHIP or it["status"] == DONE:
        return None
    if it["owner_id"] == user_id or not 0 < amount <= MAX_CHIP:
        return None
    await _run(f"""INSERT INTO {S}.wish_chips (item_id, user_id, name, amount)
                   VALUES ($1, $2, $3, $4)""", item_id, user_id, name, amount)
    collected = it["collected"] + amount
    if it["price"] and collected >= it["price"]:
        await _run(f"UPDATE {S}.wish_items SET status='done', done_at=NOW() "
                   f"WHERE id=$1", item_id)
    return collected, it["price"]


async def chips_of(item_id: int) -> list:
    return await _all(f"SELECT * FROM {S}.wish_chips WHERE item_id=$1 "
                      f"ORDER BY id", item_id)


async def release_stale(hours: int = HOLD_HOURS) -> list:
    """Снять брони, по которым за двое суток не отметили оплату.

    Сначала читаем, потом снимаем: дарящему надо сказать, что бронь
    ушла, а после снятия его номер в записи уже стёрт.
    """
    stale = await _all(
        f"""SELECT id, title, giver_id FROM {S}.wish_items
            WHERE status='held'
              AND reserved_at < NOW() - make_interval(hours => $1)""", hours)
    for row in stale:
        await _run(f"""UPDATE {S}.wish_items SET status='free', giver_id=NULL,
                           giver_name=NULL, reserved_at=NULL
                       WHERE id=$1 AND status='held'""", row["id"])
    return stale


# =====================================================================
# ЧТО ВИДИТ ГОСТЬ
# =====================================================================

def public_item(it: dict, viewer: int, owner: bool) -> dict:
    """Шарик для страницы. Чужое не уходит в браузер вовсе.

    Адрес, имя получателя и телефон — только тому, кто взял бронь на
    этот шарик. Ссылка в магазин на целый подарок — тоже ему: увидев её
    раньше, человек купит без брони, и подарок придёт дважды.
    """
    mine = it.get("giver_id") == viewer and it["status"] in (HELD, DONE)
    out = {"id": it["id"], "title": it["title"], "price": it["price"] or 0,
           "mode": it["mode"], "status": it["status"],
           "collected": it.get("collected") or 0, "mine": mine}
    if it["mode"] == CHIP or mine or owner:
        out["url"] = it.get("url") or ""
    return out


async def view(slug: str, viewer: int) -> dict:
    tree = await tree_by_slug(slug)
    if not tree:
        return {}
    owner = tree["owner_id"] == viewer
    balls = [public_item(it, viewer, owner) for it in await items(tree["id"])]
    out = {"name": tree.get("owner_name") or "",
           "owner": owner, "items": balls,
           "collect": bool(tree.get("collect_url")),
           "bot": BOT["username"]}
    if any(b["mine"] for b in balls):
        out["deliver"] = {"recipient": tree.get("recipient") or "",
                          "phone": tree.get("phone") or "",
                          "address": tree.get("address") or ""}
    if tree.get("collect_url"):
        out["collect_url"] = tree["collect_url"]
    return out


# =====================================================================
# ПИСЬМА ХОЗЯЙКЕ
# =====================================================================

async def tell_owner(owner_id: int, text: str):
    bot = BOT["bot"]
    if not bot:
        return
    try:
        await bot.send_message(owner_id, text)
    except Exception as e:
        logging.info(f"Ёлка: письмо хозяйке не ушло: {e}")


async def after_reserve(it: dict):
    # Кто дарит — не называем: пусть будет сюрприз. Хозяйке важно
    # другое — что шарик взят и второй такой же не придёт.
    await tell_owner(it["owner_id"],
                     f"🎁 Кто-то взялся подарить <b>{html.escape(it['title'])}</b>. "
                     f"Шарик на ёлке занят — второй такой же не купят.")


async def after_paid(it: dict, name: str):
    await tell_owner(
        it["owner_id"],
        f"🎉 <b>{html.escape(it['title'])}</b> оплачен!\n\n"
        f"Дарит: {html.escape(name)}. Ждите звонка из магазина.\n\n"
        f"<i>Это отметка дарящего — магазин боту не сообщает.</i>")


async def after_chip(it: dict, name: str, amount: int, collected: int):
    line = (f"🤝 {html.escape(name)} скинулся на <b>{html.escape(it['title'])}</b>: "
            f"{rub(amount)}.\n\nСобрано {rub(collected)} из {rub(it['price'])}.")
    if it["price"] and collected >= it["price"]:
        line += "\n\n🎉 Набрали! Мечта ваша."
    line += "\n\n<i>Суммы — отметки скинувшихся. Сверьте со своим сбором.</i>"
    await tell_owner(it["owner_id"], line)


# =====================================================================
# СТРАНИЦА И ЕЁ ЗАПРОСЫ
# =====================================================================

_page = None


def page() -> bytes:
    global _page
    if _page is None:
        try:
            with open(PAGE_PATH, "rb") as f:
                _page = f.read()
        except OSError as e:
            logging.error(f"Страница ёлки не читается: {e}")
            _page = b"<h1>404</h1>"
    return _page


def _who(init_data: str):
    """(id, имя) из подписанного Telegram initData, иначе None."""
    import race
    import sidebots
    token = sidebots.token_of("wish")
    if not token:
        return None
    data = race.check_init_data(init_data, token)
    if not data:
        return None
    try:
        user = json.loads(data.get("user", "{}"))
        name = " ".join(x for x in (user.get("first_name"), user.get("last_name"))
                        if x).strip() or "Друг"
        return int(user["id"]), name[:64]
    except Exception:
        return None


async def handle_api(body: bytes) -> tuple:
    """(код, тело) для POST /wish/api.

    Каждый запрос подписан Telegram: без подписи бронь мог бы взять кто
    угодно, перебирая номера шариков, — и прочитать чужой адрес.
    """
    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception:
        return 400, {"error": "bad json"}
    who = _who(str(payload.get("initData", "")))
    if not who:
        return 403, {"error": "Откройте ёлку в Телеграме"}
    user_id, name = who
    slug = str(payload.get("t", ""))[:20]
    action = payload.get("action", "view")
    try:
        item_id = int(payload.get("item") or 0)
    except (TypeError, ValueError):
        item_id = 0

    if action != "view":
        it = await item(item_id)
        if not it or it["slug"] != slug:
            return 404, {"error": "Такого желания нет"}

    if action == "reserve":
        why = await reserve(item_id, user_id, name)
        if why:
            return 409, {"error": why}
        await after_reserve(it)
    elif action == "cancel":
        await cancel(item_id, user_id)
    elif action == "paid":
        if await mark_paid(item_id, user_id):
            await after_paid(it, name)
    elif action == "chip":
        try:
            amount = int(payload.get("amount") or 0)
        except (TypeError, ValueError):
            amount = 0
        got = await chip(item_id, user_id, name, amount)
        if not got:
            return 400, {"error": "Сумма не подошла"}
        await after_chip(it, name, amount, got[0])

    data = await view(slug, user_id)
    if not data:
        return 404, {"error": "Ёлка не найдена"}
    return 200, data


# =====================================================================
# БОТ: ХОЗЯЙКА
# =====================================================================

class Setup(StatesGroup):
    recipient = State()
    phone = State()
    address = State()
    collect = State()


class Adding(StatesGroup):
    url = State()
    title = State()
    price = State()


def _home_kb(tree: dict) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text="➕ Добавить желание",
                                  callback_data="w_add")],
            [InlineKeyboardButton(text="📋 Мои желания", callback_data="w_list")]]
    url = app_url(tree["slug"])
    if url:
        rows.append([InlineKeyboardButton(text="🎄 Посмотреть ёлку",
                                          web_app=WebAppInfo(url=url))])
    rows += [[InlineKeyboardButton(text="📤 Ссылка для сторис",
                                   callback_data="w_share")],
             [InlineKeyboardButton(text="📦 Куда доставлять",
                                   callback_data="w_setup")],
             [InlineKeyboardButton(text="💳 Ссылка для сбора",
                                   callback_data="w_collect")]]
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def home(target, user, edit: bool = False):
    tree = await create_tree(user.id, user.first_name or "")
    have = await items(tree["id"])
    done = sum(1 for x in have if x["status"] == DONE)
    lines = ["🎄 <b>Моя ёлка</b>", ""]
    if have:
        lines.append(f"Желаний: {len(have)}, исполнено: {done}.")
    else:
        lines.append("Ёлка пока пустая. Добавьте первое желание — ссылку "
                     "на товар в любом магазине.")
    missing = [w for w, f in (("получатель", "recipient"), ("телефон", "phone"),
                              ("адрес", "address")) if not tree.get(f)]
    if missing:
        lines += ["", f"⚠️ Не заполнено: {', '.join(missing)}. Без этого "
                      f"дарящий не сможет оформить доставку — «📦 Куда "
                      f"доставлять»."]
    text = "\n".join(lines)
    if edit:
        try:
            await target.edit_text(text, reply_markup=_home_kb(tree))
            return
        except Exception:
            pass
    await target.answer(text, reply_markup=_home_kb(tree))


@router.message(F.text.regexp(r"^/start\s+t([\w]+)"))
async def open_tree(message: Message, state: FSMContext):
    """Пришёл по ссылке из сторис."""
    await state.clear()
    slug = re.match(r"^/start\s+t([\w]+)", message.text).group(1)
    tree = await tree_by_slug(slug)
    if not tree:
        await message.answer("Такой ёлки нет — возможно, ссылка обрезалась.")
        return
    if tree["owner_id"] == message.from_user.id:
        await home(message, message.from_user)
        return
    have = await items(tree["id"])
    free = sum(1 for x in have if x["status"] == FREE)
    rows = []
    url = app_url(slug)
    if url:
        rows.append([InlineKeyboardButton(text="🎄 Открыть ёлку",
                                          web_app=WebAppInfo(url=url))])
    rows.append([InlineKeyboardButton(text="📋 Списком", callback_data=f"w_g_{slug}")])
    rows.append([InlineKeyboardButton(text="🌟 Хочу свою ёлку",
                                      callback_data="w_home")])
    who = html.escape(tree["owner_name"] or "друга")
    await message.answer(
        f"🎄 <b>Ёлка желаний: {who}</b>\n\n"
        f"Шариков: {len(have)}, свободных: {free}.\n\n"
        f"Выберите шарик — и увидите, как подарить. Можно подарить "
        f"целиком или скинуться вместе с другими.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.message(F.text.regexp(r"^/(start|ёлка|elka)\b"))
async def start(message: Message, state: FSMContext):
    await state.clear()
    await home(message, message.from_user)


@router.callback_query(F.data == "w_home")
async def back_home(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.answer()
    await home(call.message, call.from_user)


@router.callback_query(F.data == "w_share")
async def share(call: CallbackQuery):
    await call.answer()
    tree = await create_tree(call.from_user.id, call.from_user.first_name or "")
    link = tree_link(tree["slug"])
    await call.message.answer(
        "📤 <b>Ссылка на вашу ёлку</b>\n\n"
        f"<code>{html.escape(link)}</code>\n\n"
        "В сторис: стикер «Ссылка» → вставить. По ней друзья попадут "
        "прямо на ёлку.\n\n"
        "Адрес и телефон по ссылке не видны: их увидит только тот, кто "
        "нажмёт «Подарю это».")


# --- куда доставлять ---------------------------------------------------

PHONE_KB = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="📱 Мой номер", request_contact=True)]],
    resize_keyboard=True, one_time_keyboard=True)


@router.callback_query(F.data == "w_setup")
async def setup_start(call: CallbackQuery, state: FSMContext):
    await call.answer()
    await state.set_state(Setup.recipient)
    await call.message.answer(
        "📦 <b>Куда доставлять</b> — три вопроса.\n\n"
        "1. Имя и фамилия получателя — как в паспорте: их спросит "
        "курьер или пункт выдачи.")


@router.message(Setup.recipient, F.text)
async def setup_recipient(message: Message, state: FSMContext):
    tree = await create_tree(message.from_user.id, message.from_user.first_name or "")
    await update_tree(tree["id"], "recipient", message.text.strip()[:120])
    await state.set_state(Setup.phone)
    await message.answer("2. Телефон получателя — магазин позвонит на него. "
                         "Нажмите кнопку или напишите номер.",
                         reply_markup=PHONE_KB)


@router.message(Setup.phone)
async def setup_phone(message: Message, state: FSMContext):
    phone = (message.contact.phone_number if message.contact
             else (message.text or "").strip())
    if not re.sub(r"\D", "", phone or "") or len(re.sub(r"\D", "", phone)) < 10:
        await message.answer("Не похоже на номер. Ещё раз?")
        return
    tree = await tree_by_owner(message.from_user.id)
    await update_tree(tree["id"], "phone", phone[:30])
    await state.set_state(Setup.address)
    await message.answer(
        "3. Адрес доставки.\n\n"
        "Совет: укажите <b>пункт выдачи</b> (Озон, ВБ, Яндекс Маркет), а не "
        "квартиру. Адрес увидит каждый, кто возьмётся дарить, — а ёлка "
        "открыта всем, у кого есть ссылка.",
        reply_markup=ReplyKeyboardRemove())


@router.message(Setup.address, F.text)
async def setup_address(message: Message, state: FSMContext):
    tree = await tree_by_owner(message.from_user.id)
    await update_tree(tree["id"], "address", message.text.strip()[:300])
    await state.clear()
    await message.answer("✅ Готово. Это увидит только тот, кто нажмёт "
                         "«Подарю это».")
    await home(message, message.from_user)


@router.callback_query(F.data == "w_collect")
async def collect_start(call: CallbackQuery, state: FSMContext):
    await call.answer()
    await state.set_state(Setup.collect)
    await call.message.answer(
        "💳 <b>Ссылка для сбора</b>\n\n"
        "Сюда будут переводить те, кто скидывается на дорогой подарок. "
        "Подойдёт Т-банк «Сбор», Сбер «Копилка» или ссылка на перевод по "
        "СБП. Деньги идут вам напрямую, бот их не касается.\n\n"
        "Пришлите ссылку.")


@router.message(Setup.collect, F.text)
async def collect_take(message: Message, state: FSMContext):
    url = message.text.strip()
    if not url.startswith("https://"):
        await message.answer("Нужна ссылка, начинающаяся с https://")
        return
    tree = await tree_by_owner(message.from_user.id)
    await update_tree(tree["id"], "collect_url", url[:400])
    await state.clear()
    await message.answer("✅ Ссылка сохранена. Теперь можно вешать на ёлку "
                         "желания «скинуться».")
    await home(message, message.from_user)


# --- новое желание -----------------------------------------------------

@router.callback_query(F.data == "w_add")
async def add_start(call: CallbackQuery, state: FSMContext):
    tree = await create_tree(call.from_user.id, call.from_user.first_name or "")
    if len(await items(tree["id"])) >= MAX_ITEMS:
        await call.answer(f"На ёлке уже {MAX_ITEMS} шариков — больше не "
                          f"разглядеть.", show_alert=True)
        return
    await call.answer()
    await state.set_state(Adding.url)
    await call.message.answer("🔗 Пришлите ссылку на товар — из Озона, ВБ, "
                              "Золотого Яблока, откуда угодно.")


@router.message(Adding.url, F.text)
async def add_url(message: Message, state: FSMContext):
    found = re.search(r"https?://\S+", message.text or "")
    if not found:
        await message.answer("Не вижу ссылки. Пришлите адрес товара.")
        return
    await state.update_data(url=found.group(0)[:500])
    await state.set_state(Adding.title)
    await message.answer("✏️ Как подписать шарик? Коротко: «Наушники», "
                         "«Сертификат на массаж».")


@router.message(Adding.title, F.text)
async def add_title(message: Message, state: FSMContext):
    await state.update_data(title=message.text.strip()[:60])
    await state.set_state(Adding.price)
    await message.answer("💰 Сколько стоит, в рублях? Только число.")


def parse_price(text: str) -> int:
    digits = re.sub(r"[^\d]", "", (text or "").split(",")[0].split(".")[0])
    return int(digits) if digits else 0


@router.message(Adding.price, F.text)
async def add_price(message: Message, state: FSMContext):
    price = parse_price(message.text)
    if not 0 < price <= 10_000_000:
        await message.answer("Нужно число, например 4990.")
        return
    await state.update_data(price=price)
    await message.answer(
        "Как дарить?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🎁 Целиком — один человек",
                                  callback_data="w_mode_gift")],
            [InlineKeyboardButton(text="🤝 Скинуться — несколько",
                                  callback_data="w_mode_chip")]]))


@router.callback_query(F.data.startswith("w_mode_"))
async def add_mode(call: CallbackQuery, state: FSMContext):
    mode = CHIP if call.data.endswith("chip") else GIFT
    data = await state.get_data()
    if not data.get("title") or not data.get("price"):
        await call.answer("Начните заново: ➕ Добавить желание", show_alert=True)
        return
    tree = await create_tree(call.from_user.id, call.from_user.first_name or "")
    if mode == CHIP and not tree.get("collect_url"):
        await call.answer("Сначала ссылка для сбора — без неё скинуться "
                          "некуда.", show_alert=True)
        return
    await add_item(tree["id"], data["title"], data.get("url", ""),
                   data["price"], mode)
    await state.clear()
    await call.answer("Шарик на ёлке!")
    await call.message.edit_text(
        f"✅ <b>{html.escape(data['title'])}</b> — {rub(data['price'])}, "
        f"{'скидываются' if mode == CHIP else 'дарят целиком'}.")
    await home(call.message, call.from_user)


# --- список ------------------------------------------------------------

MARK = {FREE: "⚪️", HELD: "🎁", DONE: "✅"}


@router.callback_query(F.data == "w_list")
async def my_list(call: CallbackQuery):
    await call.answer()
    tree = await create_tree(call.from_user.id, call.from_user.first_name or "")
    have = await items(tree["id"])
    if not have:
        await call.message.answer("Ёлка пустая. ➕ Добавить желание — на "
                                  "главном экране.")
        return
    rows = []
    for it in have:
        tail = (f"{rub(it['collected'])}/{rub(it['price'])}"
                if it["mode"] == CHIP else rub(it["price"]))
        rows.append([InlineKeyboardButton(
            text=f"{MARK[it['status']]} {it['title'][:30]} · {tail}",
            callback_data=f"w_i_{it['id']}")])
    rows.append([InlineKeyboardButton(text="⇦", callback_data="w_home")])
    await call.message.answer(
        "📋 <b>Мои желания</b>\n\n⚪️ свободно · 🎁 кто-то дарит · ✅ исполнено",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.startswith("w_i_"))
async def my_item(call: CallbackQuery):
    it = await item(int(call.data[len("w_i_"):]))
    if not it or it["owner_id"] != call.from_user.id:
        await call.answer()
        return
    await call.answer()
    lines = [f"<b>{html.escape(it['title'])}</b> — {rub(it['price'])}"]
    if it.get("url"):
        lines.append(f'<a href="{html.escape(it["url"])}">Товар в магазине</a>')
    rows = []
    if it["mode"] == CHIP:
        lines.append(f"\nСобрано {rub(it['collected'])} из {rub(it['price'])}:")
        for c in await chips_of(it["id"]):
            lines.append(f"• {html.escape(c['name'] or 'Друг')} — {rub(c['amount'])}")
    elif it["status"] == HELD:
        lines.append("\n🎁 Кто-то взялся подарить и ещё не отметил оплату.")
        rows.append([InlineKeyboardButton(text="↩️ Снять бронь",
                                          callback_data=f"w_free_{it['id']}")])
    elif it["status"] == DONE:
        lines.append(f"\n✅ Оплачено. Дарит: {html.escape(it['giver_name'] or '')}")
    rows.append([InlineKeyboardButton(text="🗑 Убрать с ёлки",
                                      callback_data=f"w_del_{it['id']}")])
    rows.append([InlineKeyboardButton(text="⇦", callback_data="w_list")])
    await call.message.answer("\n".join(lines), disable_web_page_preview=True,
                              reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.startswith("w_del_"))
async def my_delete(call: CallbackQuery):
    ok = await delete_item(int(call.data[len("w_del_"):]), call.from_user.id)
    await call.answer("Убрала" if ok else "Не нашла")
    if ok:
        await call.message.edit_text("🗑 Шарик снят с ёлки.")


@router.callback_query(F.data.startswith("w_free_"))
async def my_release(call: CallbackQuery):
    item_id = int(call.data[len("w_free_"):])
    it = await item(item_id)
    ok = await cancel(item_id, call.from_user.id)
    await call.answer("Бронь снята" if ok else "Уже не в брони")
    if ok and it and it.get("giver_id"):
        try:
            await BOT["bot"].send_message(
                it["giver_id"], f"Бронь на «{html.escape(it['title'])}» снята "
                                f"хозяйкой ёлки — шарик снова свободен.")
        except Exception:
            pass


# =====================================================================
# БОТ: ГОСТЬ СПИСКОМ (если ёлка-страница не открылась)
# =====================================================================

class Chipping(StatesGroup):
    amount = State()


@router.callback_query(F.data.startswith("w_g_"))
async def guest_list(call: CallbackQuery):
    slug = call.data[len("w_g_"):]
    tree = await tree_by_slug(slug)
    await call.answer()
    if not tree:
        return
    rows = []
    for it in await items(tree["id"]):
        tail = (f"{rub(it['collected'])}/{rub(it['price'])}"
                if it["mode"] == CHIP else rub(it["price"]))
        rows.append([InlineKeyboardButton(
            text=f"{MARK[it['status']]} {it['title'][:30]} · {tail}",
            callback_data=f"w_v_{it['id']}")])
    await call.message.answer(
        "🎄 Выберите шарик:\n⚪️ свободно · 🎁 уже дарят · ✅ исполнено",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


async def guest_card(target, it: dict, viewer: int):
    lines = [f"<b>{html.escape(it['title'])}</b> — {rub(it['price'])}"]
    rows = []
    if it["mode"] == CHIP:
        lines.append(f"\n🤝 Скидываемся: собрано {rub(it['collected'])} "
                     f"из {rub(it['price'])}.")
        if it.get("url"):
            lines.append(f'<a href="{html.escape(it["url"])}">Что это за подарок</a>')
        if it["status"] != DONE:
            rows.append([InlineKeyboardButton(text="🤝 Скинуться",
                                              callback_data=f"w_c_{it['id']}")])
    elif it["status"] == FREE:
        rows.append([InlineKeyboardButton(text="🎁 Подарю это",
                                          callback_data=f"w_r_{it['id']}")])
    elif it["status"] == HELD and it["giver_id"] == viewer:
        lines += ["", "🎁 <b>Вы дарите это.</b>", "",
                  f'1. <a href="{html.escape(it["url"] or "")}">Открыть товар в магазине</a>',
                  "2. При оформлении укажите получателя:",
                  f"   <code>{html.escape(it['recipient'] or '—')}</code>",
                  f"   <code>{html.escape(it['phone'] or '—')}</code>",
                  f"   <code>{html.escape(it['address'] or '—')}</code>",
                  "3. Оплатите и нажмите «Я оплатил».",
                  "", f"<i>Бронь держится {HOLD_HOURS} часов.</i>"]
        rows += [[InlineKeyboardButton(text="✅ Я оплатил",
                                       callback_data=f"w_p_{it['id']}")],
                 [InlineKeyboardButton(text="↩️ Передумал",
                                       callback_data=f"w_x_{it['id']}")]]
    elif it["status"] == HELD:
        lines.append("\n🎁 Это уже кто-то дарит.")
    else:
        lines.append("\n✅ Уже подарено.")
    await target.answer("\n".join(lines), disable_web_page_preview=True,
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
                        if rows else None)


def _name(user) -> str:
    return (user.full_name or user.first_name or "Друг")[:64]


@router.callback_query(F.data.startswith("w_v_"))
async def guest_item(call: CallbackQuery):
    it = await item(int(call.data[len("w_v_"):]))
    await call.answer()
    if it:
        await guest_card(call.message, it, call.from_user.id)


@router.callback_query(F.data.startswith("w_r_"))
async def guest_reserve(call: CallbackQuery):
    item_id = int(call.data[len("w_r_"):])
    why = await reserve(item_id, call.from_user.id, _name(call.from_user))
    if why:
        await call.answer(why, show_alert=True)
        return
    await call.answer("Шарик ваш!")
    it = await item(item_id)
    await after_reserve(it)
    await guest_card(call.message, it, call.from_user.id)


@router.callback_query(F.data.startswith("w_p_"))
async def guest_paid(call: CallbackQuery):
    item_id = int(call.data[len("w_p_"):])
    if not await mark_paid(item_id, call.from_user.id):
        await call.answer("Брони нет — возможно, она истекла", show_alert=True)
        return
    await call.answer("Спасибо!")
    await after_paid(await item(item_id), _name(call.from_user))
    await call.message.answer("🎉 Отметили. Хозяйка ёлки получила весточку — "
                              "ждёт звонка из магазина.")


@router.callback_query(F.data.startswith("w_x_"))
async def guest_cancel(call: CallbackQuery):
    ok = await cancel(int(call.data[len("w_x_"):]), call.from_user.id)
    await call.answer("Бронь снята — шарик снова свободен" if ok else "Брони нет")


@router.callback_query(F.data.startswith("w_c_"))
async def guest_chip(call: CallbackQuery, state: FSMContext):
    it = await item(int(call.data[len("w_c_"):]))
    await call.answer()
    if not it or not it.get("collect_url"):
        return
    await state.set_state(Chipping.amount)
    await state.update_data(item=it["id"])
    await call.message.answer(
        f"🤝 <b>Скинуться на «{html.escape(it['title'])}»</b>\n\n"
        f"1. Переведите сколько хотите сюда: "
        f'<a href="{html.escape(it["collect_url"])}">ссылка на сбор</a>\n'
        f"2. Напишите сумму числом — шкала на ёлке вырастет.\n\n"
        f"<i>Деньги идут хозяйке ёлки напрямую.</i>",
        disable_web_page_preview=True)


@router.message(Chipping.amount, F.text)
async def guest_chip_amount(message: Message, state: FSMContext):
    amount = parse_price(message.text)
    data = await state.get_data()
    got = await chip(int(data.get("item") or 0), message.from_user.id,
                     _name(message.from_user), amount)
    if not got:
        await message.answer("Нужна сумма числом, например 1500.")
        return
    await state.clear()
    it = await item(int(data["item"]))
    await after_chip(it, _name(message.from_user), amount, got[0])
    await message.answer(f"🎉 Спасибо! Собрано {rub(got[0])} из {rub(got[1])}.")


# =====================================================================
# ФОН
# =====================================================================

async def scheduler(bot: Bot):
    """Раз в час: снять забытые брони и сказать об этом дарящему."""
    await asyncio.sleep(120)
    while True:
        try:
            for row in await release_stale():
                logging.info(f"Ёлка: бронь на «{row['title']}» снята по сроку")
                try:
                    await bot.send_message(
                        row["giver_id"],
                        f"⏳ Бронь на «{html.escape(row['title'])}» снята: "
                        f"за {HOLD_HOURS} часов оплату не отметили, и шарик "
                        f"вернулся на ёлку. Если уже купили — откройте ёлку "
                        f"и возьмите его снова.")
                except Exception:
                    pass
        except Exception as e:
            logging.warning(f"Ёлка: брони не проверились: {e}")
        await asyncio.sleep(3600)
