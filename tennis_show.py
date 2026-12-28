# tennis_show.py — выставочные матчи и всё, чего нет в источнике туров.
#
# Расписание канала берётся из официальных турниров WTA и ATP. Выставочных
# матчей и United Cup там нет, а трансляции есть: владелица увидела
# Соболенко — Андрееву (27.12.2026), а канал промолчал. Такой матч она
# вписывает одной строкой:
#
#   /матч 03.01 14:00 | Соболенко — Андреева | The Six | Okko
#
# Сначала предпросмотр в личке, в канал — только по её кнопке. Под постом
# такой же колокольчик, как у матчей тура; напоминания уходят тем же
# планировщиком (tennis_alerts), тур у них — "show". Итога матча бот не
# знает и не обещает.
import html
import logging
import re
from datetime import datetime, timedelta, timezone

from aiogram import Router, F, Bot
from aiogram.types import (Message, CallbackQuery, InlineKeyboardMarkup,
                           InlineKeyboardButton)
from aiogram.exceptions import TelegramForbiddenError
from aiogram.dispatcher.event.bases import SkipHandler

import config
import database
import tennis_alerts

router = Router()

TOUR = "show"

HELP = (
    "Одной строкой, части через черту:\n\n"
    "<code>/матч 03.01 14:00 | Соболенко — Андреева | The Six | Okko</code>\n\n"
    "Дата и время, кто играет, турнир, где смотреть. Турнир и «где "
    "смотреть» можно не писать. Вместо названия можно дать ссылку — под "
    "постом появится кнопка.\n\n"
    "Время — по часам канала, тем же, что в расписании тура."
)

_WHEN = re.compile(r"^(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?\s+(\d{1,2})[:.](\d{2})$")


def match_key(show_id: int) -> str:
    # Приставка — чтобы не столкнуться с номерами матчей у источника туров.
    return f"show{show_id}"


def parse(text: str, now: datetime):
    """Строка команды → словарь матча. Строка вместо словаря — что не так.

    now — часы канала без пояса; время в ответе («local») по тем же часам.
    """
    body = text.split(maxsplit=1)[1] if len(text.split(maxsplit=1)) > 1 else ""
    parts = [p.strip() for p in body.split("|")]
    if len(parts) < 2 or not parts[1]:
        return HELP
    found = _WHEN.match(parts[0])
    if not found:
        return "Не разобрала дату и время — нужно так: <code>03.01 14:00</code>"
    day, month, year, hour, minute = found.groups()
    try:
        local = datetime(int(year or now.year), int(month), int(day),
                         int(hour), int(minute))
        # Без года: 28 декабря вписанное «03.01» — это январь следующего.
        if not year and local < now - timedelta(days=1):
            later = local.replace(year=now.year + 1)
            if later - now <= timedelta(days=180):
                local = later
    except ValueError:
        return "Такой даты или времени нет."
    if local <= now:
        return "Это время уже прошло: напоминать не о чем."
    return {
        "local": local,
        "players": parts[1][:120],
        "event": parts[2][:120] if len(parts) > 2 else "",
        "watch": " | ".join(parts[3:]).strip()[:300] if len(parts) > 3 else "",
    }


def _is_link(watch: str) -> bool:
    return watch.startswith(("http://", "https://")) and " " not in watch


def post_text(match: dict, local: datetime, lead: int = None) -> str:
    """Текст поста. lead=None — копия подписчикам: кнопки под ней нет."""
    lines = ["🎾 <b>Выставочный матч</b>" if not match["event"]
             else f"🎾 <b>{html.escape(match['event'])}</b>",
             "",
             f"{local:%d.%m} в {local:%H:%M} · {html.escape(match['players'])}"]
    watch = match["watch"]
    if watch and not _is_link(watch):
        lines.append(f"Где смотреть: {html.escape(watch)}")
    elif watch and lead is None:
        lines.append(f"Где смотреть: {html.escape(watch)}")
    if lead is not None:
        when = (f"за {lead} {tennis_alerts._minutes_word(lead)} до начала"
                if lead else "к началу")
        lines += ["", f"Нажмите на колокольчик — напишу в личку {when}."]
    return "\n".join(lines)


def _watch_row(watch: str):
    return ([[InlineKeyboardButton(text="📺 Где смотреть", url=watch)]]
            if _is_link(watch) else [])


def post_keyboard(match: dict, show_id: int) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=f"🔔 {match['players'][:38]}",
                                  callback_data=f"tshow_{show_id}")]]
    return InlineKeyboardMarkup(inline_keyboard=rows + _watch_row(match["watch"]))


async def reminder(match_id: str, head: str):
    """Текст и кнопки напоминания для планировщика."""
    match = await database.show_match(int(match_id.removeprefix(TOUR)))
    if not match:
        return f"🎾 {head}.", None
    text = f"🎾 <b>{html.escape(match['players'])}</b>\n"
    if match["event"]:
        text += f"<i>{html.escape(match['event'])}</i>\n"
    text += f"\n{head}."
    watch = match["watch"]
    if watch and not _is_link(watch):
        text += f" Где смотреть: {html.escape(watch)}"
    rows = _watch_row(watch)
    return text, InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


async def _local(starts_at: datetime) -> datetime:
    """Время из базы (UTC без пояса) → часы канала."""
    return starts_at + await tennis_alerts._shift()


def _now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ---------------------------------------------------------------------
# Владелица: вписать, посмотреть, выпустить
# ---------------------------------------------------------------------

@router.message(F.text.regexp(r"^/матч(@\w+)?(\s|$)"))
async def add_command(message: Message):
    if not config.is_admin(message.from_user.id):
        raise SkipHandler
    shift = await tennis_alerts._shift()
    match = parse(message.text, _now_utc() + shift)
    if isinstance(match, str):
        await message.answer(match)
        return
    show_id = await database.add_show_match(
        match["players"], match["event"], match["local"] - shift, match["watch"])
    if show_id is None:
        await message.answer("Не получилось сохранить. Пришлите строку ещё раз.")
        return
    lead = await tennis_alerts._lead()
    await message.answer(
        "Вот так выйдет в канале (и копией тем, кто подписан на теннис):\n\n"
        + post_text(match, match["local"], lead),
        disable_web_page_preview=True,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ В канал",
                                 callback_data=f"shw_ok_{show_id}"),
            InlineKeyboardButton(text="✖️ Отмена",
                                 callback_data=f"shw_no_{show_id}")]]))


@router.callback_query(F.data.regexp(r"^shw_(ok|no)_\d+$"))
async def decide(call: CallbackQuery, bot: Bot):
    if not config.is_admin(call.from_user.id):
        await call.answer()
        return
    _, verdict, raw = call.data.split("_")
    show_id = int(raw)
    if verdict == "no":
        await call.message.edit_reply_markup(reply_markup=None)
        await call.answer("Не выпускаю")
        return

    import digest
    chat, thread = await digest._target()
    if chat is None:
        await call.answer("Канал не задан.", show_alert=True)
        return
    # Отметка ставится до отправки: двойное нажатие не выпустит два поста.
    match = await database.claim_show_match(show_id)
    if not match:
        await call.answer("Этот матч уже в канале.", show_alert=True)
        return
    local = await _local(match["starts_at"])
    lead = await tennis_alerts._lead()
    try:
        await bot.send_message(chat, post_text(match, local, lead),
                               message_thread_id=thread,
                               disable_web_page_preview=True,
                               reply_markup=post_keyboard(match, show_id))
    except Exception as e:
        logging.error(f"Выставочный матч не вышел: {e}")
        await database.release_show_match(show_id)
        await call.answer("Не вышло. Нажмите ещё раз.", show_alert=True)
        return
    await call.message.edit_reply_markup(reply_markup=None)
    await call.answer("✅ В канале")
    await tennis_alerts._to_subscribers("tennis", bot, post_text(match, local))


# ---------------------------------------------------------------------
# Читатель: колокольчик
# ---------------------------------------------------------------------

async def _confirm(bot: Bot, user_id: int, match: dict) -> bool:
    lead = await tennis_alerts._lead()
    local = await _local(match["starts_at"])
    when = (f"за {lead} {tennis_alerts._minutes_word(lead)} до начала"
            if lead else "к началу")
    try:
        await bot.send_message(
            user_id,
            f"🔔 <b>{html.escape(match['players'])}</b>\n"
            f"{local:%d.%m} в {local:%H:%M}. Напомню {when}.\n\n"
            "Снять напоминание — той же кнопкой в канале.")
    except TelegramForbiddenError:
        return False
    return True


@router.callback_query(F.data.regexp(r"^tshow_\d+$"))
async def toggle(call: CallbackQuery):
    if not tennis_alerts._is_person(call.from_user.id):
        await call.answer("Нажмите от своего имени — напоминание приходит лично.",
                          show_alert=True)
        return
    if not await tennis_alerts._allowed(call.from_user.id):
        await tennis_alerts._open_bot(call, "sport_tennis", tennis_alerts.NO_SUB)
        return
    show_id = int(call.data.split("_")[1])
    match = await database.show_match(show_id)
    if not match or match["starts_at"] <= _now_utc():
        await call.answer("Этот матч уже начался.", show_alert=True)
        return

    added, total = await database.toggle_alert(
        call.from_user.id, match_key(show_id), TOUR,
        match["players"], match["starts_at"])
    if added is None:
        await call.answer("Не получилось сохранить. Нажмите ещё раз.",
                          show_alert=True)
        return
    try:
        await call.message.edit_reply_markup(
            reply_markup=tennis_alerts._with_count(
                call.message.reply_markup, call.data, match["players"], total))
    except Exception:
        pass

    if not added:
        await call.answer("Напоминание снято")
    elif await _confirm(call.bot, call.from_user.id, match):
        await call.answer("🔔 Напомню, написала вам в личку")
    else:
        # Человек не начинал разговор с ботом — без этого напомнить нечем.
        await tennis_alerts._open_bot(call, f"ts-{show_id}",
                                      tennis_alerts.NO_CHAT)


@router.message(F.text.regexp(r"^/start\s+ts-\d+$"))
async def start_with_show(message: Message, bot: Bot):
    """Пришёл из канала по колокольчику: дооформляем напоминание."""
    if not await tennis_alerts._allowed(message.from_user.id):
        await message.answer(tennis_alerts.NO_SUB)
        return
    show_id = int(message.text.rsplit("-", 1)[1])
    match = await database.show_match(show_id)
    if not match or match["starts_at"] <= _now_utc():
        await message.answer("Этот матч уже начался.")
        return
    if await database.ensure_alert(message.from_user.id, match_key(show_id), TOUR,
                                   match["players"], match["starts_at"]) is None:
        await message.answer("Не получилось сохранить напоминание. "
                             "Попробуйте ещё раз через минуту.")
        return
    await _confirm(bot, message.from_user.id, match)
    import personal
    await personal.quiet(message, message.from_user)
