# markers.py — личная подборка: ленты канала, просеянные под одного.
#
# Канал выпускает в день три новостных ленты — утреннюю, политику и
# медицину. В каждой по три-четыре строки, и выбирает их редактор: то,
# что важно вообще. Но человек приходит не за «важным вообще». Один
# ждёт слова BRCA, другой — ключевой ставки, третий следит за своей
# страной. Эти строки проходят мимо него через день, и он их не видит.
#
# Механика уже была — но только для владелицы: список слов, пометка ⭐
# в ленте и личное письмо о замеченном (digest.gen_watch, gen_alert).
# Здесь то же самое отдано читателю. Своих слов у него нет — он их
# набирает; готовые темы рядом, чтобы не начинать с пустого экрана.
#
# Почему не «умная подборка по интересам». Подбор, который человек не
# задавал, ошибается молча: он не знает, что от него скрыли, и считает,
# что в ленте этого не было. Метку он поставил сам и видит её на
# экране — значит понимает, почему пришло именно это.
#
# Письмо приходит ОДИН раз на заголовок. Повторять о том же — быстрый
# способ научить человека не открывать переписку с ботом.
import asyncio
import hashlib
import html
import json
import logging
import re

from aiogram import Router, F, Bot
from aiogram.types import (Message, CallbackQuery, InlineKeyboardMarkup,
                           InlineKeyboardButton)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.exceptions import TelegramForbiddenError

import database

router = Router()

KEY = "marks_"            # + id: JSON {"words": [...], "topics": [...]}
SEEN = "marksseen_"       # + id: о чём уже писали
PAUSE = 0.05              # между отправками: Telegram не любит залпы

MAX_WORDS = 15            # больше человек не держит в голове и не читает
MAX_LEN = 40              # метка — это слово, а не предложение
SEEN_KEEP = 400           # сколько заголовков помним, чтобы не повторяться
MAX_LINES = 6             # строк в одном письме

# Готовые темы. Не «категории ленты», а наборы слов: тема здесь — это
# просто пачка меток, которую не надо набирать руками. Поэтому её видно
# целиком, и человек понимает, что именно ему будут ловить.
TOPICS = {
    "onco": ("🧬 Наследственные опухоли",
             ["BRCA", "PALB2", "CHEK2", "Lynch", "hereditary breast",
              "ovarian cancer", "PARP", "olaparib", "носительств"]),
    "genes": ("🧪 Гены и анализы",
              ["CRISPR", "exome", "экзом", "секвенир", "sequencing",
               "genome", "геном", "мутаци", "mutation"]),
    "rate": ("💵 Ставка и курс",
             ["ключевая ставка", "ЦБ", "Центральн", "инфляц", "rate",
              "inflation", "курс рубля", "доллар", "евро"]),
    "market": ("📊 Биржи и банки",
               ["индекс", "биржа", "акци", "банк", "stocks", "bonds",
                "Nasdaq", "S&P"]),
    "israel": ("🇮🇱 Израиль", ["Израил", "Israel", "Кнессет", "Knesset",
                              "Тель-Авив", "Иерусалим"]),
    "russia": ("🇷🇺 Россия", ["Росси", "Russia", "Москв", "рубл", "Кремл"]),
    "france": ("🇫🇷 Франция", ["Франци", "France", "Париж", "Макрон",
                              "Macron"]),
    "tennis": ("🎾 Теннис", ["теннис", "tennis", "ATP", "WTA", "Roland",
                            "Уимблдон", "Wimbledon"]),
}

# «И похожие» — это не про перечисление, а про форму записи: 5382insC,
# 185delAG, 6174delT устроены одинаково, и таких вариантов сотни. Берём
# то же правило, что у владелицы: оно ловит и те, о которых мы ещё не
# слышали.
MUTATION = re.compile(
    r"\b\d{2,5}(?:_\d{2,5})?\s?(?:ins|del|dup)[A-Za-z]{0,4}\b", re.I)

MD_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
FULL_LINK = re.compile(r"\[([^\]]*)\]\((https?://[^)]+)\)")


# ---------------------------------------------------------------------
# ХРАНЕНИЕ
# ---------------------------------------------------------------------

async def marks(user_id: int) -> dict:
    """{"words": [...], "topics": [...]} — что человек отметил"""
    raw = await database.get_setting(KEY + str(user_id)) or ""
    if not raw:
        return {"words": [], "topics": []}
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return {"words": [], "topics": []}
    words = [str(x)[:MAX_LEN] for x in (data.get("words") or [])][:MAX_WORDS]
    topics = [str(x) for x in (data.get("topics") or []) if x in TOPICS]
    return {"words": words, "topics": topics}


async def save(user_id: int, data: dict):
    await database.set_setting(
        KEY + str(user_id),
        json.dumps({"words": data.get("words") or [],
                    "topics": data.get("topics") or []}, ensure_ascii=False)
        if (data.get("words") or data.get("topics")) else "")


def watch_words(data: dict) -> list:
    """Все слова, по которым ищем: свои плюс слова выбранных тем"""
    out = list(data.get("words") or [])
    for key in data.get("topics") or []:
        out += TOPICS[key][1]
    return out


# Хвосты, которые русское слово меняет, а человек — нет. Он пишет
# «ключевая ставка», а в заголовке стоит «ключевую ставку»: простым
# вхождением строки это не ловится вовсе, и метка молчит навсегда.
# Поэтому от каждого слова метки отрезаем окончание и ищем остаток.
# Четыре буквы — нижняя граница: короче начинаются случайные
# совпадения внутри чужих слов.
ENDINGS = "аеёиоуыэюяйьъ"
STEM_MIN = 4


def stem(word: str) -> str:
    """Слово без изменяемого хвоста. Латиница не трогается."""
    out = word.lower()
    while len(out) > STEM_MIN and out[-1] in ENDINGS:
        out = out[:-1]
    return out


def hits(line: str, words: list) -> list:
    """Что из отмеченного встретилось в строке.

    Слова метки ищем по отдельности и в любом порядке: «ключевая
    ставка» должна найтись в «ЦБ оставил ключевую ставку», а слово в
    слово такое сочетание в заголовке не встречается почти никогда.

    Порядок как в списке, без повторов: «BRCA» и «BRCA1» в одном
    заголовке — одна находка для человека, а не две.
    """
    plain = MD_LINK.sub(lambda m: m.group(1), line)
    low = plain.lower()
    found = [w for w in words
             if w and all(stem(part) in low for part in w.split())]
    found += [m.group(0) for m in MUTATION.finditer(plain)]
    out = []
    for word in found:
        if not any(word.lower() in seen.lower() or seen.lower() in word.lower()
                   for seen in out):
            out.append(word)
    return out


# ---------------------------------------------------------------------
# ЭКРАН
# ---------------------------------------------------------------------

INTRO = (
    "⭐ <b>Личная подборка</b>\n\n"
    "Канал выпускает три новостных ленты в день, и выбирает их "
    "редактор — то, что важно вообще. Отметьте слова и темы, важные "
    "лично вам: как только они встретятся в заголовке, строка придёт "
    "сюда, в переписку.\n\n"
    "Приходит один раз на заголовок. В канале при этом ничего не "
    "меняется — подборка не вместо него."
)

ASK_WORD = (
    "✏️ Пришлите слово или часть слова — одно сообщение, одна метка.\n\n"
    "Регистр неважен, часть слова работает: «мутаци» поймает и "
    "«мутацию», и «мутациями». Можно по-английски — ленты приходят на "
    "двух языках.\n\n"
    "Например: <code>BRCA</code>, <code>ключевая ставка</code>, "
    "<code>Израиль</code>."
)


class Adding(StatesGroup):
    word = State()


def _screen(data: dict) -> tuple:
    words, topics = data["words"], data["topics"]
    lines = [INTRO]
    if words or topics:
        lines.append("")
        lines.append("<b>Сейчас ловлю:</b>")
        for key in topics:
            lines.append(f"• {html.escape(TOPICS[key][0])}")
        for word in words:
            lines.append(f"• <code>{html.escape(word)}</code>")

    rows = [[InlineKeyboardButton(text="✏️ Добавить слово",
                                  callback_data="mk_add")],
            [InlineKeyboardButton(text="📋 Готовые темы",
                                  callback_data="mk_topics")]]
    if words or topics:
        rows.append([InlineKeyboardButton(text="🗑 Убрать метку",
                                          callback_data="mk_drop")])
    rows.append([InlineKeyboardButton(text="⇦", callback_data="go_home")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def _topics_kb(picked: list) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(
        text=("✅ " if key in picked else "○ ") + title,
        callback_data=f"mk_t_{key}")] for key, (title, _) in TOPICS.items()]
    rows.append([InlineKeyboardButton(text="⇦ К подборке",
                                      callback_data="mk_open")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def show(target, user_id: int, replace: bool = False):
    text, markup = _screen(await marks(user_id))
    if replace:
        try:
            await target.edit_text(text, reply_markup=markup)
            return
        except Exception:
            pass
    await target.answer(text, reply_markup=markup)


@router.message(F.text.regexp(r"^/start\s+(metki|markers)\b"))
async def start_markers(message: Message):
    """Пришёл из канала по кнопке «Хотите личную подборку?».

    Ход дальше не передаём: человек шёл за одним экраном, и визитка с
    меню поверх него — это не помощь, а то, чего он не звал.
    """
    import personal
    await personal.ensure_language(message.from_user)
    await show(message, message.from_user.id)


@router.message(F.text.regexp(r"^/(метки|подборка|markers)\b"))
async def markers_command(message: Message):
    await show(message, message.from_user.id)


@router.callback_query(F.data == "mk_open")
async def open_screen(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.answer()
    await show(call.message, call.from_user.id, replace=True)


@router.callback_query(F.data == "mk_topics")
async def open_topics(call: CallbackQuery):
    await call.answer()
    data = await marks(call.from_user.id)
    try:
        await call.message.edit_text(
            "📋 <b>Готовые темы</b>\n\nТема — это набор слов, который не "
            "надо набирать руками. Отметьте нужные.",
            reply_markup=_topics_kb(data["topics"]))
    except Exception as e:
        logging.info(f"Темы не перерисовались: {e}")


@router.callback_query(F.data.startswith("mk_t_"))
async def toggle_topic(call: CallbackQuery):
    key = call.data[len("mk_t_"):]
    if key not in TOPICS:
        await call.answer()
        return
    data = await marks(call.from_user.id)
    if key in data["topics"]:
        data["topics"].remove(key)
        await call.answer(f"{TOPICS[key][0]} — больше не ловлю")
    else:
        data["topics"].append(key)
        await call.answer(f"{TOPICS[key][0]} — буду ловить")
    await save(call.from_user.id, data)
    try:
        await call.message.edit_reply_markup(
            reply_markup=_topics_kb(data["topics"]))
    except Exception:
        pass


@router.callback_query(F.data == "mk_add")
async def ask_word(call: CallbackQuery, state: FSMContext):
    data = await marks(call.from_user.id)
    if len(data["words"]) >= MAX_WORDS:
        await call.answer(f"Своих слов уже {MAX_WORDS} — это предел. "
                          f"Уберите лишнее.", show_alert=True)
        return
    await call.answer()
    await state.set_state(Adding.word)
    await call.message.answer(ASK_WORD)


@router.message(Adding.word)
async def take_word(message: Message, state: FSMContext):
    word = (message.text or "").strip()[:MAX_LEN]
    # Команда — это не метка. Человек передумал и набрал «/меню»: без
    # этой строки «/меню» легло бы в список слов и ловило бы заголовки
    # про меню ресторанов.
    if not word or word.startswith("/"):
        await state.clear()
        if word:
            from aiogram.dispatcher.event.bases import SkipHandler
            raise SkipHandler
        return
    await state.clear()
    data = await marks(message.from_user.id)
    if any(word.lower() == w.lower() for w in data["words"]):
        await message.answer("Такая метка уже есть.")
    else:
        data["words"].append(word)
        await save(message.from_user.id, data)
    await show(message, message.from_user.id)


@router.callback_query(F.data == "mk_drop")
async def ask_drop(call: CallbackQuery):
    await call.answer()
    data = await marks(call.from_user.id)
    rows = [[InlineKeyboardButton(text="✖️ " + TOPICS[key][0],
                                  callback_data=f"mk_t_{key}")]
            for key in data["topics"]]
    rows += [[InlineKeyboardButton(text=f"✖️ {word}",
                                   callback_data=f"mk_w_{i}")]
             for i, word in enumerate(data["words"])]
    rows.append([InlineKeyboardButton(text="⇦ К подборке",
                                      callback_data="mk_open")])
    try:
        await call.message.edit_text(
            "🗑 <b>Убрать метку</b>\n\nНажмите ту, что больше не нужна.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    except Exception as e:
        logging.info(f"Список меток не перерисовался: {e}")


@router.callback_query(F.data.startswith("mk_w_"))
async def drop_word(call: CallbackQuery):
    data = await marks(call.from_user.id)
    try:
        index = int(call.data[len("mk_w_"):])
    except ValueError:
        await call.answer()
        return
    if 0 <= index < len(data["words"]):
        gone = data["words"].pop(index)
        await save(call.from_user.id, data)
        await call.answer(f"«{gone}» — убрала")
    else:
        await call.answer()
    await show(call.message, call.from_user.id, replace=True)


# ---------------------------------------------------------------------
# ПРОСЕВ ЛЕНТЫ
# ---------------------------------------------------------------------

def _mark_id(line: str) -> str:
    """Короткая примета заголовка — чтобы не слать о нём дважды.

    Берём видимый текст без адреса: один и тот же заголовок приходит из
    разных лент с разными метками времени в ссылке, и по сырой строке
    он каждый раз выглядел бы новым.
    """
    plain = MD_LINK.sub(lambda m: m.group(1), line)
    # hashlib, а не встроенный hash(): тот солится при каждом запуске,
    # и после перезапуска бота все вчерашние заголовки выглядели бы
    # новыми — человек получил бы их второй раз.
    squeezed = re.sub(r"\W+", "", plain.lower())
    return hashlib.sha1(squeezed.encode("utf-8")).hexdigest()[:12]


async def _seen(user_id: int) -> list:
    raw = await database.get_setting(SEEN + str(user_id)) or ""
    return [x for x in raw.split("|") if x]


async def _remember(user_id: int, was: list, fresh: list):
    keep = (was + fresh)[-SEEN_KEEP:]
    await database.set_setting(SEEN + str(user_id), "|".join(keep))


def letter(source: str, found: list) -> str:
    """Письмо читателю: что встретилось и где"""
    body = [f"⭐ <b>По вашим меткам</b> — {html.escape(source)}", ""]
    for line, words in found[:MAX_LINES]:
        plain = MD_LINK.sub(lambda m: m.group(1), line)
        plain = plain.strip().lstrip("•").lstrip("-").strip()
        link = FULL_LINK.search(line)
        shown = (f'<a href="{html.escape(link.group(2))}">'
                 f'{html.escape(plain)}</a>' if link else html.escape(plain))
        body.append(f"• {shown}")
        body.append(f"  <i>{html.escape(', '.join(words))}</i>")
    body += ["", "<i>Метки меняются по команде /метки.</i>"]
    return "\n".join(body)


def headlines(text: str) -> list:
    """Строки-заголовки из готового поста.

    Просеиваем именно их, а не весь текст: в сводке слово «ставка»
    встречается почти всегда, и письмо приходило бы каждый день об
    одном и том же абзаце. Заголовок — это событие, сводка — пересказ.
    """
    return [line for line in (text or "").split("\n") if FULL_LINK.search(line)]


async def sweep(bot: Bot, source: str, lines) -> int:
    """Просеять ленту под каждого, кто поставил метки. Сколько писем ушло.

    Падать здесь нельзя ни при каких обстоятельствах: подборка —
    добавка к выпуску, и выпуск из-за неё пропасть не должен.
    """
    rows = [x.strip() for x in (lines or []) if x and x.strip()]
    if not rows:
        return 0
    try:
        people = await database.settings_like(KEY)
    except Exception as e:
        logging.warning(f"Подборка: список меток недоступен ({e})")
        return 0

    sent = 0
    for key, raw in people:
        try:
            user_id = int(key[len(KEY):])
        except ValueError:
            continue
        data = await marks(user_id)
        words = watch_words(data)
        if not words:
            continue

        was = await _seen(user_id)
        found, fresh = [], []
        for line in rows:
            mark = _mark_id(line)
            if mark in was or mark in fresh:
                continue
            matched = hits(line, words)
            if matched:
                found.append((line, matched))
                fresh.append(mark)
        if not found:
            continue

        try:
            await bot.send_message(user_id, letter(source, found),
                                   disable_web_page_preview=True)
            sent += 1
        except TelegramForbiddenError:
            # Заблокировал бота — метки убираем: повторять некому, а
            # очередь он засоряет каждый день.
            await database.set_setting(KEY + str(user_id), "")
            logging.info(f"Подборка: {user_id} заблокировал бота, убрала метки")
            continue
        except Exception as e:
            logging.warning(f"Подборка: {user_id} не получил письмо: {e}")
            continue
        await _remember(user_id, was, fresh)
        await asyncio.sleep(PAUSE)
    return sent


async def readers() -> int:
    """Сколько человек собрали себе подборку — для служебного экрана"""
    try:
        return len(await database.settings_like(KEY))
    except Exception:
        return 0
