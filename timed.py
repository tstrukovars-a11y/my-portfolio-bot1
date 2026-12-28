# timed.py — пост написан сегодня, выйдет в назначенный час сам.
#
# Этого в боте не хватало, и цена нехватки известна: Пальмира. Анонсы
# были написаны и лежали в очереди на подтверждение ровно те три дня,
# когда владелица стояла на турнире с камерой. Ни один не вышел, а
# следующий такой турнир — через год.
#
# Поэтому здесь нет ни подтверждений, ни кнопок в момент выхода.
# Решение принимается один раз — когда пост пишется. Дальше бот
# публикует сам, даже если в эти дни никто не открывал переписку.
#
# Ночью не молчим, в отличие от событий: час назначен человеком, и если
# он поставил шесть утра, значит так надо.
import asyncio
import html
import logging
from datetime import datetime, timedelta

from aiogram import Router, F, Bot
from aiogram.types import (CallbackQuery, Message, InlineKeyboardMarkup,
                           InlineKeyboardButton)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State

import config
import database
import screens

router = Router()

HEAD = ("📅 <b>Посты по расписанию</b>\n\n"
        "Текст пишется сейчас, выходит в назначенный час — сам, без "
        "нажатий в тот день.")

ASK_TEXT = ("✍️ Пришлите пост: текстом или фотографией с подписью.\n\n"
            "Потом спрошу, когда его выпустить.")

ASK_WHEN = ("📅 Когда выпустить?\n\n"
            "<code>27.11.2026 09:00</code> — день и час.\n"
            "Можно короче: <code>завтра 09:00</code> или "
            "<code>через 2 часа</code>.")


class New(StatesGroup):
    waiting_body = State()
    waiting_when = State()


def parse_when(raw: str, now: datetime):
    """Дата и час из того, как человек их пишет. None — не разобрали."""
    text = " ".join((raw or "").lower().split())

    found = None
    import re
    hours = re.search(r"через\s+(\d{1,2})\s*час", text)
    if hours:
        return now + timedelta(hours=int(hours.group(1)))
    days = re.search(r"через\s+(\d{1,2})\s*(день|дня|дней)", text)
    if days:
        return now + timedelta(days=int(days.group(1)))

    # Дату ищем первой и вырезаем. Иначе «27.11.2026 09:00» читается как
    # время 27:11 — точка разделяет и день с месяцем, и часы с минутами.
    day = re.search(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", text)
    rest = text.replace(day.group(0), " ") if day else text

    at = re.search(r"(\d{1,2})[:.](\d{2})", rest)
    hh, mm = (int(at.group(1)), int(at.group(2))) if at else (9, 0)
    if hh > 23 or mm > 59:
        return None

    if text.startswith("сегодня"):
        found = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    elif text.startswith("завтра"):
        found = (now + timedelta(days=1)).replace(hour=hh, minute=mm,
                                                  second=0, microsecond=0)
    else:
        if not day:
            return None
        try:
            found = datetime(int(day.group(3)), int(day.group(2)),
                             int(day.group(1)), hh, mm)
        except ValueError:
            return None
    return found


def when_ru(moment: datetime) -> str:
    months = ["января", "февраля", "марта", "апреля", "мая", "июня",
              "июля", "августа", "сентября", "октября", "ноября", "декабря"]
    return (f"{moment.day} {months[moment.month - 1]} "
            f"в {moment.strftime('%H:%M')}")


async def _now():
    """Часы канала без пояса: колонка due_at — TIMESTAMP, и на времени с
    поясом запрос падал каждую минуту (журнал, декабрь 2026) — ни один
    пост не мог ни встать в очередь, ни выйти."""
    import digest
    return (await digest._local_now()).replace(tzinfo=None)


# ───────────────────────── кабинет ─────────────────────────

async def _allowed(call: CallbackQuery) -> bool:
    if config.is_admin(call.from_user.id):
        return True
    await call.answer()
    return False


async def home_kb() -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text="➕ Написать пост на дату",
                                  callback_data="timed_new")]]
    for post in await database.timed_waiting():
        head = (post["text"] or "").strip().split("\n")[0][:28]
        mark = "🖼 " if post.get("photo") else ""
        rows.append([InlineKeyboardButton(
            text=f"{when_ru(post['due_at'])} · {mark}{head}",
            callback_data=f"timed_one_{post['id']}")])
    rows.append([InlineKeyboardButton(text="⇦ Назад", callback_data="own_menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def home_text() -> str:
    waiting = await database.timed_waiting()
    if not waiting:
        return HEAD + "\n\n<i>Ничего не запланировано.</i>"
    return HEAD + f"\n\nЖдут выхода: <b>{len(waiting)}</b>."


@router.message(F.text.regexp(r"^/(расписание_постов|timed)\b"))
async def timed_command(message: Message):
    if not config.is_admin(message.from_user.id):
        return
    await message.answer(await home_text(), reply_markup=await home_kb())


@router.callback_query(F.data == "timed_home")
async def open_home(call: CallbackQuery):
    if not await _allowed(call):
        return
    await call.answer()
    await screens.show(call, await home_text(), await home_kb())


@router.callback_query(F.data == "timed_new")
async def ask_body(call: CallbackQuery, state: FSMContext):
    if not await _allowed(call):
        return
    await call.answer()
    await state.set_state(New.waiting_body)
    await screens.show(call, ASK_TEXT)


@router.message(New.waiting_body)
async def take_body(message: Message, state: FSMContext):
    if not config.is_admin(message.from_user.id):
        return
    photo = message.photo[-1].file_id if message.photo else None
    body = (message.html_text or message.caption or message.text or "").strip()
    if not body and not photo:
        await message.answer("Пусто. Пришлите текст или фотографию.")
        return
    await state.update_data(body=body, photo=photo)
    await state.set_state(New.waiting_when)
    await message.answer(ASK_WHEN)


@router.message(New.waiting_when)
async def take_when(message: Message, state: FSMContext):
    if not config.is_admin(message.from_user.id):
        return
    now = await _now()
    moment = parse_when(message.text or "", now)
    if not moment:
        await message.answer("Не разобрала. Нужно так: "
                             "<code>27.11.2026 09:00</code>")
        return
    if moment <= now:
        await message.answer("Это уже прошло. Назовите час впереди.")
        return

    data = await state.get_data()
    await state.clear()
    post_id = await database.timed_add(data.get("body", ""), moment,
                                       data.get("photo"))
    await message.answer(
        f"✅ Выйдет <b>{when_ru(moment)}</b> сам, без нажатий.\n\n"
        f"<i>Пост №{post_id}. Отменить или перенести — в списке.</i>",
        reply_markup=await home_kb())


@router.callback_query(F.data.startswith("timed_one_"))
async def one_post(call: CallbackQuery):
    if not await _allowed(call):
        return
    await call.answer()
    post = await database.timed_one(int(call.data.rsplit("_", 1)[1]))
    if not post:
        await screens.show(call, "Пост уже вышел или удалён.",
                           await home_kb())
        return
    body = html.escape((post["text"] or "")[:700])
    lines = [f"📅 <b>{when_ru(post['due_at'])}</b>"]
    if post.get("photo"):
        lines.append("<i>с фотографией</i>")
    lines += ["", body]
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🗑 Отменить выход",
                              callback_data=f"timed_del_{post['id']}")],
        [InlineKeyboardButton(text="⇦ К списку", callback_data="timed_home")]])
    await screens.show(call, "\n".join(lines), kb)


@router.callback_query(F.data.startswith("timed_del_"))
async def drop_post(call: CallbackQuery):
    if not await _allowed(call):
        return
    await database.timed_delete(int(call.data.rsplit("_", 1)[1]))
    await call.answer("Отменено")
    await screens.show(call, await home_text(), await home_kb())


# ───────────────────────── выход ─────────────────────────

async def publish_due(bot: Bot) -> str:
    """Выпустить всё, чей час настал. Возвращает сводку для лога."""
    import digest
    now = await _now()
    due = await database.timed_due(now)
    if not due:
        return ""
    chat, thread = await digest._target()
    if not chat:
        return "канал не задан"

    sent = 0
    for post in due:
        try:
            if post.get("photo"):
                message = await bot.send_photo(
                    chat, post["photo"], caption=(post["text"] or "")[:1024],
                    message_thread_id=thread)
            else:
                message = await bot.send_message(
                    chat, post["text"], message_thread_id=thread,
                    disable_web_page_preview=False)
        except Exception as e:
            logging.error(f"Пост по расписанию №{post['id']} не вышел: {e}")
            continue
        await database.timed_mark(post["id"], message.message_id)
        sent += 1
        # Задержка между постами: три подряд в одну секунду читаются
        # как сбой, а не как три новости.
        await asyncio.sleep(1.5)

        if config.ADMIN_ID:
            try:
                await bot.send_message(
                    config.ADMIN_ID,
                    f"📅 Вышел пост по расписанию: "
                    f"{html.escape((post['text'] or '')[:60])}…")
            except Exception:
                pass
    return f"по расписанию вышло: {sent}" if sent else ""


async def scheduler(bot: Bot):
    """Раз в минуту. Назначенный час должен быть назначенным часом, а
    не «примерно тогда»: пост к началу турнира, вышедший через полчаса
    после начала, опоздал."""
    await asyncio.sleep(90)
    while True:
        try:
            result = await publish_due(bot)
            if result:
                logging.info(f"Расписание постов: {result}")
        except Exception as e:
            logging.error(f"Расписание постов: {e}")
        await asyncio.sleep(60)
