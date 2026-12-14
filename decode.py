# decode.py — «Расшифровать результаты»: что написано в бумаге из лаборатории.
#
# Человек получает генетическое заключение и не понимает в нём ни
# слова. «c.5266dupC, гетерозигота, патогенный вариант» — это не фраза,
# а шифр, и расшифровать его ему негде: врач объяснил на приёме один
# раз, бумага осталась на руках, а спросить больше некого.
#
# ЧТО ЗДЕСЬ ДЕЛАЕТСЯ И ЧЕГО НЕ ДЕЛАЕТСЯ.
#
# Делается ровно одно: называются своими словами те слова, которые уже
# написаны в присланном документе. Что такое гетерозигота. Чем
# «патогенный» отличается от «вариант неясного значения». Как читается
# запись варианта. Это перевод с лабораторного на русский, и больше
# ничего.
#
# Не делается: диагноз, оценка риска этого человека, совет сдать
# анализ, принять или отменить лекарство, пойти к врачу. Не делается
# вывод, которого в бумаге нет. Не угадывается нечитаемое.
#
# ПОЧЕМУ НЕЛЬЗЯ ЗАДАТЬ ВТОРОЙ ВОПРОС. Это требование владелицы, и оно
# правильное. Разговор из нескольких реплик неизбежно съезжает с «что
# тут написано» на «а это опасно?» — то есть на приём у врача, которого
# здесь нет. Один документ, один ответ, дальше к человеку: в клуб или
# на заявку. Граница держится не обещанием, а тем, что состояние
# очищается сразу после ответа.
#
# ПОЧЕМУ ОТСЕКАЕТСЯ ВСЁ, КРОМЕ ГЕНЕТИКИ. Биохимия, общий анализ крови,
# УЗИ, снимок, рецепт — чужая область. Объяснять их словами врача-
# генетика значит выдавать уверенность, которой здесь нет.
import base64
import html
import io
import json
import logging

from aiogram import Router, F, Bot
from aiogram.types import (Message, CallbackQuery, InlineKeyboardMarkup,
                           InlineKeyboardButton)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

import config
import database

router = Router()

MODEL = "claude-opus-5-5"
MAX_TOKENS = 1600
MAX_FILES = 6              # больше одного заключения за раз не разбирают
COURSE_KEY = "decode_course"      # ссылка на мини-курс; пусто — кнопки нет
REF_KEY = "ref_genetics"          # запасной адрес: справочник по теме

PDF = "application/pdf"
IMAGE_KINDS = ("image/jpeg", "image/png", "image/gif", "image/webp")


class Decode(StatesGroup):
    collecting = State()


PROMPT = (
    "Ты объясняешь человеку, что написано в его собственном "
    "генетическом заключении. Он не медик и видит эти слова впервые.\n\n"
    "СНАЧАЛА РЕШИ, ГЕНЕТИКА ЛИ ЭТО. Генетическое исследование — это "
    "заключение о генах и вариантах: панель, экзом, геном, кариотип, "
    "поиск конкретной мутации, носительство, фармакогенетика. Признаки "
    "в тексте: названия генов (BRCA1, CFTR, MTHFR), запись вариантов "
    "(c.5266dupC, p.Gln1756fs, rs1801133), слова «гетерозигота», "
    "«патогенный», «вариант неясного значения», «VUS», "
    "«секвенирование».\n\n"
    "Биохимия, общий анализ крови, гормоны, УЗИ, рентген, МРТ, "
    "рецепт, выписка, справка — НЕ генетика, даже если документ из "
    "лаборатории. Это чужая область, и браться за неё нельзя.\n\n"
    "ЕСЛИ ГЕНЕТИКА — объясни написанное. Правила жёсткие:\n"
    "— объясняй ТОЛЬКО то, что есть в документе: каждое название, "
    "запись и слово разверни простыми словами;\n"
    "— не ставь диагноз и не оценивай риск этого человека: ни в "
    "процентах, ни словами «высокий», «низкий», «опасно», «ничего "
    "страшного»;\n"
    "— не советуй сдавать анализы, принимать или отменять лекарства, "
    "идти к врачу — ни прямо, ни намёком, ни «обычно в таких случаях»;\n"
    "— не додумывай: чего в бумаге нет, того нет. Нечитаемое так и "
    "назови — какое место не разобрал;\n"
    "— не утешай и не пугай. Спокойное изложение, без восклицаний;\n"
    "— пиши по-русски, короткими абзацами, это читают с телефона.\n\n"
    "Хорошая форма ответа: сначала одной фразой — что это за "
    "исследование и что в нём искали. Потом по пунктам: какая запись "
    "что означает. В конце — какие слова в этом документе значат "
    "«нашли», а какие «не нашли», если такие есть.\n\n"
    "ЕСЛИ НЕ ГЕНЕТИКА — не объясняй ничего, даже частично. Назови "
    "одной фразой, что это за документ.\n\n"
    "Ответь только JSON без пояснений:\n"
    '{"genetic": true, "what": "панель наследственных опухолей", '
    '"text": "объяснение"}\n'
    'При отказе: {"genetic": false, "what": "общий анализ крови", '
    '"text": ""}'
)

INTRO = (
    "🔬 <b>Расшифровать результаты</b>\n\n"
    "Пришлите генетическое заключение — фотографией, снимком экрана "
    "или файлом PDF. Можно несколько страниц подряд; рукописное тоже "
    "читается.\n\n"
    "Я назову своими словами то, что в бумаге уже написано: что это за "
    "исследование, что означает каждая запись и какие слова значат "
    "«нашли», а какие «не нашли».\n\n"
    "Чего здесь не будет: диагноза, оценки вашего риска и советов, что "
    "делать дальше. Это разговор с врачом, а не с ботом.\n\n"
    "Другие бумаги — биохимию, УЗИ, снимки — не разбираю: чужая "
    "область."
)

TAIL = ("\n\n<i>Это пересказ написанного, а не заключение врача. "
        "Вопросы о том, что всё это значит для вас, — только живому "
        "человеку.</i>")

NOT_GENETIC = (
    "🔬 Это <b>{what}</b> — не генетическое исследование.\n\n"
    "Разбираю только генетику: панели, экзом, геном, кариотип, поиск "
    "мутации, носительство. Остальные бумаги объяснять не берусь — "
    "чужая область, и уверенности в ней у меня нет.")

NO_KEY = ("🔬 Распознавание сейчас выключено. Напишите позже — или "
          "спросите живого человека в клубе.")


# ---------------------------------------------------------------------
# СБОР ДОКУМЕНТОВ
# ---------------------------------------------------------------------

def _file_of(message: Message):
    """(id файла, вид) — или (пусто, причина отказа).

    Берём самый крупный размер фотографии: в мелком превью запись
    варианта не прочитать ни модели, ни человеку.
    """
    if message.photo:
        return message.photo[-1].file_id, "image/jpeg"
    doc = message.document
    if not doc:
        return "", ""
    kind = (doc.mime_type or "").lower()
    if kind == PDF or kind in IMAGE_KINDS:
        return doc.file_id, kind
    return "", kind or "неизвестный вид файла"


def _collect_kb(count: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"👁 Прочитать ({count})",
                              callback_data="dc_read")],
        [InlineKeyboardButton(text="✖️ Отмена", callback_data="dc_stop")]])


async def start(target, state: FSMContext):
    await state.set_state(Decode.collecting)
    await state.update_data(files=[])
    await target.answer(INTRO)


@router.message(F.text.regexp(r"^/start\s+(decode|raskodirovka)\b"))
async def start_deeplink(message: Message, state: FSMContext):
    """Пришёл из канала по кнопке под постом про медицину.

    Ход дальше не передаём: человек шёл расшифровывать бумагу, и
    визитка с меню поверх этого — не помощь.
    """
    import personal
    await personal.ensure_language(message.from_user)
    await start(message, state)


@router.message(F.text.regexp(r"^/(расшифровка|decode)\b"))
async def start_command(message: Message, state: FSMContext):
    await start(message, state)


@router.callback_query(F.data == "dc_open")
async def open_screen(call: CallbackQuery, state: FSMContext):
    await call.answer()
    await start(call.message, state)


@router.callback_query(F.data == "dc_stop")
async def stop(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.answer()
    try:
        await call.message.edit_text("🔬 Хорошо, не разбираю. "
                                     "Вернуться: /расшифровка")
    except Exception:
        pass


@router.message(Decode.collecting, F.photo | F.document)
async def take_file(message: Message, state: FSMContext):
    file_id, kind = _file_of(message)
    if not file_id:
        await message.answer(
            "Такой файл я не прочитаю. Нужна фотография, снимок экрана "
            "или PDF.")
        return

    data = await state.get_data()
    # Копим НОМЕРА файлов, а не их содержимое: состояние разговора
    # лежит в базе строкой JSON, и байты туда не укладываются — запись
    # падала бы молча, посреди обработчика. Скачаем в минуту разбора,
    # телеграм хранит файлы сам.
    files = list(data.get("files") or [])
    if len(files) >= MAX_FILES:
        await message.answer(f"Больше {MAX_FILES} страниц за раз не "
                             f"разбираю. Нажмите «Прочитать».")
        return
    files.append([file_id, kind])
    await state.update_data(files=files)
    await message.answer(f"Принято страниц: {len(files)}. Присылайте "
                         f"остальные или нажмите «Прочитать».",
                         reply_markup=_collect_kb(len(files)))


@router.message(Decode.collecting, F.text)
async def only_files(message: Message, state: FSMContext):
    """Текстом здесь не отвечают — и это не придирка.

    Вопрос словами («а это опасно?») — ровно то, чего здесь нет: он про
    человека, а не про бумагу. Команду пропускаем дальше: человек
    передумал, и держать его в разборе силой незачем.
    """
    if (message.text or "").startswith("/"):
        await state.clear()
        from aiogram.dispatcher.event.bases import SkipHandler
        raise SkipHandler
    await message.answer(
        "Пришлите сам документ — фотографией или файлом. На вопросы "
        "словами здесь не отвечаю: я разбираю только то, что написано "
        "в бумаге.")


# ---------------------------------------------------------------------
# РАЗБОР
# ---------------------------------------------------------------------

async def _block(bot: Bot, file_id: str, kind: str) -> dict:
    """Страница в том виде, в каком её понимает модель."""
    buffer = io.BytesIO()
    await bot.download(file_id, destination=buffer)
    data = base64.standard_b64encode(buffer.getvalue()).decode("ascii")
    if kind == PDF:
        return {"type": "document",
                "source": {"type": "base64", "media_type": PDF, "data": data}}
    return {"type": "image",
            "source": {"type": "base64", "media_type": kind, "data": data}}


async def read(files: list, bot: Bot) -> tuple:
    """({"genetic", "what", "text"}, что пошло не так)."""
    if not config.ANTHROPIC_API_KEY:
        return {}, "нет ключа"

    content = []
    for file_id, kind in files:
        try:
            content.append(await _block(bot, file_id, kind))
        except Exception as e:
            # Одна не скачавшаяся страница не отменяет остальные:
            # заключение чаще всего на одном листе, но бывает и на трёх.
            logging.warning(f"Расшифровка: страница не скачалась — {e}")
    if not content:
        return {}, "ни одна страница не открылась"
    content.append({"type": "text",
                    "text": "Что написано в этом документе?"})

    from anthropic import AsyncAnthropic
    client = AsyncAnthropic(api_key=config.ANTHROPIC_API_KEY)
    try:
        answer = await client.messages.create(
            model=MODEL, max_tokens=MAX_TOKENS, system=PROMPT,
            messages=[{"role": "user", "content": content}])
        raw = (answer.content[0].text or "").strip()
    except Exception as e:
        return {}, f"{type(e).__name__}: {str(e)[:120]}"

    start_at, end_at = raw.find("{"), raw.rfind("}")
    if start_at < 0 or end_at <= start_at:
        return {}, "ответ не похож на JSON"
    try:
        data = json.loads(raw[start_at:end_at + 1])
    except ValueError as e:
        return {}, f"JSON не разобрался: {e}"
    return {"genetic": bool(data.get("genetic")),
            "what": str(data.get("what") or "").strip(),
            "text": str(data.get("text") or "").strip()}, ""


async def after_kb() -> InlineKeyboardMarkup:
    """Куда идти дальше. Вопросов здесь больше не задают.

    Мини-курс — на случай «я прочитал и всё равно не понял»: он
    объясняет те же слова подробнее и голосом врача, а не пересказом.
    Клуб — на случай «а что это значит для меня»: там живые люди.
    """
    rows = []
    url = await database.get_setting(COURSE_KEY) \
        or await database.get_setting(REF_KEY)
    if url:
        rows.append([InlineKeyboardButton(
            text="🎓 Мини-курс по генетике", url=url)])
    rows.append([InlineKeyboardButton(
        text="🧬 Заказать расшифровку у врача",
        callback_data="genetics_order")])
    rows.append([InlineKeyboardButton(text="⇦", callback_data="go_home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data == "dc_read")
async def do_read(call: CallbackQuery, state: FSMContext, bot: Bot):
    data = await state.get_data()
    files = [(f[0], f[1]) for f in (data.get("files") or []) if len(f) == 2]
    if not files:
        await call.answer("Сначала пришлите документ", show_alert=True)
        return

    await call.answer("Читаю…")
    # Состояние снимаем ДО ответа, а не после: разбор идёт полминуты, и
    # всё, что человек пришлёт за это время, иначе легло бы в ту же
    # пачку и разобрано бы не было.
    await state.clear()
    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass

    await bot.send_chat_action(chat_id=call.from_user.id, action="typing")
    result, problem = await read(files, bot)
    if problem == "нет ключа":
        await call.message.answer(NO_KEY)
        return
    if problem:
        logging.error(f"Расшифровка не вышла: {problem}")
        await call.message.answer(
            "Не получилось прочитать. Попробуйте снять лист целиком, "
            "при дневном свете и без наклона — или пришлите PDF.\n\n"
            "Начать заново: /расшифровка")
        return

    what = html.escape(result.get("what") or "этот документ")
    if not result.get("genetic") or not result.get("text"):
        await call.message.answer(NOT_GENETIC.format(what=what),
                                  reply_markup=await after_kb())
        return

    body = html.escape(result["text"])
    await call.message.answer(
        f"🔬 <b>{what}</b>\n\n{body}{TAIL}",
        reply_markup=await after_kb())
