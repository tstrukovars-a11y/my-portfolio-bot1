# news_channel.py — канал новостей проекта: «что нового» и куда нажать.
#
# «Акцент» выходит сам, по сетке. А рассказать, что в нём появилось —
# погода по кнопке, личная подборка, турниры — негде: в самом «Акценте»
# такой пост ломает ленту. Поэтому отдельный канал, куда владелица пишет
# руками, а бот только добавляет кнопки и публикует.
#
# Кнопки под постом — только ссылки. Нажавший попадает в личку бота сразу
# на нужный экран (?start=weather и т. п.), и в канале ничего не меняется
# — правило 1 из CLAUDE.md держится само: обработчиков нажатий здесь нет.
#
# Всё служебное — в личке владелицы: /анонс, предпросмотр, кнопки.
import html
import logging

from aiogram import Router, F, Bot
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (Message, CallbackQuery, InlineKeyboardMarkup,
                           InlineKeyboardButton)

import config
import database

router = Router()

CHANNEL_KEY = "news_channel"            # id канала новостей
TITLE_KEY = "news_channel_title"
BOT_KEY = "bot_username"                # тот же, что у digest
AKCENT_KEY = "digest_chat"              # канал «Акцент»
MAX_BUTTONS = 4

# Готовые кнопки: ключ → (подпись, параметр ?start=). Параметр — тот же,
# что у кнопок «Акцента», поэтому переходы считаются в одной статистике.
PRESETS = {
    "weather": ("🌦 Узнать погоду", "weather"),
    "metki": ("⭐ Личная подборка новостей", "metki"),
    "tennis": ("🎾 Теннис", "tennis"),
    "games": ("🎮 Игры", "games"),
    "travel": ("🌍 Путешествия", "travel"),
    "books": ("📚 Книги", "books"),
}
AKCENT = "akcent"                       # ссылка на сам канал «Акцент»
AKCENT_LABEL = "📣 Канал «Акцент»"


class Announce(StatesGroup):
    bind = State()        # ждём пересланный пост из канала
    post = State()        # ждём сам пост
    custom = State()      # ждём «Текст — ссылка»


# --------------------------------------------------------------------- чистое

def parse_custom(text: str):
    """«Турниры — https://…» → (подпись, ссылка) или None."""
    text = (text or "").strip()
    for sep in (" — ", " - ", " | ", "|", "—"):
        if sep in text:
            label, url = (p.strip() for p in text.rsplit(sep, 1))
            break
    else:
        return None
    if not label or not url.startswith(("https://", "http://", "tg://")):
        return None
    return label[:40], url


def post_link(chat_id: int, username: str, message_id: int) -> str:
    if username:
        return f"https://t.me/{username}/{message_id}"
    return f"https://t.me/c/{str(chat_id).removeprefix('-100')}/{message_id}"


def post_keyboard(chosen: list, bot_username: str, akcent_url: str,
                  custom: list) -> InlineKeyboardMarkup | None:
    """Кнопки под публикуемым постом — по одной в ряд, только ссылки."""
    rows = []
    for key in chosen:
        if key in PRESETS and bot_username:
            label, start = PRESETS[key]
            rows.append([InlineKeyboardButton(
                text=label, url=f"https://t.me/{bot_username.lstrip('@')}?start={start}")])
        elif key == AKCENT and akcent_url:
            rows.append([InlineKeyboardButton(text=AKCENT_LABEL, url=akcent_url)])
    for label, url in custom:
        rows.append([InlineKeyboardButton(text=label, url=url)])
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def control_keyboard(chosen: list, custom: list, akcent_ok: bool) -> InlineKeyboardMarkup:
    mark = lambda key: "✓ " if key in chosen else ""
    keys = list(PRESETS) + ([AKCENT] if akcent_ok else [])
    labels = {**{k: v[0] for k, v in PRESETS.items()}, AKCENT: AKCENT_LABEL}
    buttons = [InlineKeyboardButton(text=mark(k) + labels[k], callback_data=f"an_t_{k}")
               for k in keys]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    rows.append([InlineKeyboardButton(
        text="🔗 Своя кнопка" + (f" ({len(custom)})" if custom else ""),
        callback_data="an_custom")])
    if custom:
        rows.append([InlineKeyboardButton(text="🗑 Убрать свои кнопки",
                                          callback_data="an_uncustom")])
    rows.append([InlineKeyboardButton(text="👁 Как выйдет", callback_data="an_preview")])
    rows.append([InlineKeyboardButton(text="✅ Опубликовать", callback_data="an_go"),
                 InlineKeyboardButton(text="✖️ Отмена", callback_data="an_cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# --------------------------------------------------------------------- база

async def channel():
    raw = await database.get_setting(CHANNEL_KEY)
    try:
        return int(raw) if raw else None
    except (TypeError, ValueError):
        return None


async def akcent_url(bot: Bot) -> str:
    """Ссылка на «Акцент»: публичное имя, иначе пригласительная ссылка."""
    raw = await database.get_setting(AKCENT_KEY)
    if not raw:
        return ""
    try:
        chat = await bot.get_chat(int(raw))
    except Exception:
        return ""
    if chat.username:
        return f"https://t.me/{chat.username}"
    return getattr(chat, "invite_link", None) or ""


async def can_post(bot: Bot, chat_id: int) -> bool:
    try:
        me = await bot.get_chat_member(chat_id, bot.id)
    except Exception:
        return False
    return me.status == "creator" or (
        me.status == "administrator" and bool(getattr(me, "can_post_messages", False)))


# --------------------------------------------------------------------- личка

def _owner(message_or_call) -> bool:
    return config.is_admin(message_or_call.from_user.id)


HOW_TO_BIND = (
    "📣 <b>Канал новостей</b>\n\n"
    "1. Создайте канал в Телеграме.\n"
    "2. Добавьте меня в администраторы с правом «Публикация сообщений».\n"
    "3. Опубликуйте там любой пост и перешлите его сюда.\n\n"
    "По пересланному посту я узнаю канал. Сам пост можно потом удалить.")


@router.message(F.chat.type == "private", F.text.regexp(r"^/(анонс|announce)\b"))
async def start(message: Message, state: FSMContext):
    if not _owner(message):
        return
    await state.clear()
    word = (message.text.split(maxsplit=1) + [""])[1].strip().lower()
    chat_id = await channel()
    if not chat_id or word in ("канал", "channel"):
        await state.set_state(Announce.bind)
        await message.answer(HOW_TO_BIND)
        return
    title = await database.get_setting(TITLE_KEY) or str(chat_id)
    await state.set_state(Announce.post)
    await message.answer(
        f"📣 Пост в «{html.escape(title)}».\n\n"
        "Пришлите его сюда — текстом, фото или видео с подписью. Как "
        "пришлёте, так и выйдет: жирный, курсив и ссылки сохранятся.\n\n"
        "<i>Другой канал — <code>/анонс канал</code>.</i>")


@router.message(Announce.bind, ~F.text.startswith("/"))
async def bind(message: Message, state: FSMContext, bot: Bot):
    origin = getattr(message, "forward_origin", None)
    chat = getattr(origin, "chat", None) if origin is not None else None
    if chat is None or chat.type != "channel":
        await message.answer("Это не пересланный пост из канала. Перешлите сюда "
                             "любой пост из нового канала.")
        return
    if not await can_post(bot, chat.id):
        await message.answer(
            f"Канал «{html.escape(chat.title or '')}» нашла, но публиковать в нём не "
            "могу. Добавьте меня в администраторы с правом «Публикация сообщений» "
            "и перешлите пост ещё раз.")
        return
    await database.set_setting(CHANNEL_KEY, str(chat.id))
    await database.set_setting(TITLE_KEY, chat.title or "")
    await state.set_state(Announce.post)
    await message.answer(
        f"✅ Канал новостей — «{html.escape(chat.title or '')}».\n\n"
        "Теперь пришлите первый пост: текст, фото или видео с подписью.")


@router.message(Announce.post, ~F.text.startswith("/"))
async def got_post(message: Message, state: FSMContext, bot: Bot):
    if message.media_group_id:
        await message.answer("Альбом целиком я переслать не смогу — пришлите одно фото "
                             "или видео с подписью.")
        return
    if not (message.text or message.photo or message.video or message.animation
            or message.document):
        await message.answer("Пришлите текст, фото или видео с подписью.")
        return
    await state.update_data(src=message.message_id, chosen=[], custom=[])
    await state.set_state(None)
    await _control(message, state, bot, fresh=True)


async def _control(target: Message, state: FSMContext, bot: Bot, fresh: bool):
    data = await state.get_data()
    url = await akcent_url(bot)
    text = ("Какие кнопки поставить под постом? До четырёх. Каждая ведёт "
            "в личку бота сразу на нужный экран — в канале при нажатии "
            "ничего не меняется.")
    kb = control_keyboard(data.get("chosen", []), data.get("custom", []), bool(url))
    if fresh:
        await target.answer(text, reply_markup=kb)
    else:
        try:
            await target.edit_text(text, reply_markup=kb)
        except Exception:
            pass


async def _keyboard(state: FSMContext, bot: Bot):
    data = await state.get_data()
    return post_keyboard(data.get("chosen", []), await database.get_setting(BOT_KEY) or "",
                         await akcent_url(bot), [tuple(c) for c in data.get("custom", [])])


@router.callback_query(F.data.startswith("an_t_"))
async def toggle(call: CallbackQuery, state: FSMContext, bot: Bot):
    if not _owner(call):
        await call.answer()
        return
    data = await state.get_data()
    if "src" not in data:
        await call.answer("Пост потерялся — начните заново: /анонс", show_alert=True)
        return
    key = call.data[len("an_t_"):]
    chosen = list(data.get("chosen", []))
    if key in chosen:
        chosen.remove(key)
    elif len(chosen) + len(data.get("custom", [])) >= MAX_BUTTONS:
        await call.answer(f"Не больше {MAX_BUTTONS} кнопок", show_alert=True)
        return
    else:
        chosen.append(key)
    await state.update_data(chosen=chosen)
    await call.answer()
    await _control(call.message, state, bot, fresh=False)


@router.callback_query(F.data == "an_custom")
async def ask_custom(call: CallbackQuery, state: FSMContext):
    if not _owner(call):
        await call.answer()
        return
    data = await state.get_data()
    if len(data.get("chosen", [])) + len(data.get("custom", [])) >= MAX_BUTTONS:
        await call.answer(f"Не больше {MAX_BUTTONS} кнопок", show_alert=True)
        return
    await call.answer()
    await state.set_state(Announce.custom)
    await call.message.answer(
        "Пришлите подпись и ссылку через тире:\n\n"
        "<code>🏆 Турниры — https://tennis-tournament-bot-prod.onrender.com/rating?club=-13</code>")


@router.message(Announce.custom, F.text, ~F.text.startswith("/"))
async def got_custom(message: Message, state: FSMContext, bot: Bot):
    got = parse_custom(message.text)
    if not got:
        await message.answer("Не разобрала. Нужно так: <code>Подпись — https://ссылка</code>")
        return
    data = await state.get_data()
    await state.update_data(custom=list(data.get("custom", [])) + [list(got)])
    await state.set_state(None)
    await _control(message, state, bot, fresh=True)


@router.callback_query(F.data == "an_uncustom")
async def drop_custom(call: CallbackQuery, state: FSMContext, bot: Bot):
    if not _owner(call):
        await call.answer()
        return
    await state.update_data(custom=[])
    await call.answer("Свои кнопки убраны")
    await _control(call.message, state, bot, fresh=False)


@router.callback_query(F.data == "an_preview")
async def preview(call: CallbackQuery, state: FSMContext, bot: Bot):
    if not _owner(call):
        await call.answer()
        return
    data = await state.get_data()
    if "src" not in data:
        await call.answer("Пост потерялся — начните заново: /анонс", show_alert=True)
        return
    await call.answer()
    await bot.copy_message(call.message.chat.id, call.message.chat.id, data["src"],
                           reply_markup=await _keyboard(state, bot))
    await _control(call.message, state, bot, fresh=True)


@router.callback_query(F.data == "an_cancel")
async def cancel(call: CallbackQuery, state: FSMContext):
    if not _owner(call):
        await call.answer()
        return
    await state.clear()
    await call.answer("Отменено")
    await call.message.edit_text("✖️ Пост не опубликован.")


@router.callback_query(F.data == "an_go")
async def publish(call: CallbackQuery, state: FSMContext, bot: Bot):
    if not _owner(call):
        await call.answer()
        return
    data = await state.get_data()
    chat_id = await channel()
    if "src" not in data or not chat_id:
        await call.answer("Пост потерялся — начните заново: /анонс", show_alert=True)
        return
    try:
        sent = await bot.copy_message(chat_id, call.message.chat.id, data["src"],
                                      reply_markup=await _keyboard(state, bot))
    except Exception as e:
        logging.warning(f"Анонс не вышел: {e}")
        await call.answer("Не вышло — проверьте, что я админ канала с правом "
                          "публикации", show_alert=True)
        return
    await state.clear()
    await call.answer("Опубликовано")
    username = ""
    try:
        username = (await bot.get_chat(chat_id)).username or ""
    except Exception:
        pass
    await call.message.edit_text(
        f"✅ Опубликовано: {post_link(chat_id, username, sent.message_id)}\n\n"
        "Следующий — снова <code>/анонс</code>.")
