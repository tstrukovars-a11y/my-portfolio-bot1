# owner.py — управление содержимым кнопками, без команд.
#
# Команд в боте около девяноста, и половина из них — служебные. Держать
# их в голове нельзя, подглядывать в шпаргалку каждый раз — значит не
# пользоваться ими вовсе. Поэтому то же самое кнопками.
#
# Здесь не заводится ни одной новой возможности: каждая кнопка вызывает
# то, что уже работает. Старые команды остаются на местах — они быстрее,
# когда помнишь, и ничего не стоят, пока не набраны.
#
# Всё закрыто дважды. Права проверяются в каждом обработчике: кнопку
# видно только владелице, но callback приходит от кого угодно, и
# подделать его ничего не стоит. А в общем чате этих экранов нет вовсе —
# ни один callback не внесён в public.PUBLIC_OK, и граница на входе в
# диспетчер закрывает их по умолчанию.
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

router = Router()

HOME = "🎛 <b>Управление</b>\n\nВсё, что выходит в канал, — отсюда."

# Разделы выпуска: слот → подпись на кнопке. Берём из расписания, а не
# списком: появится новый слот — он появится и здесь, без правки.
PUB_HEAD = ("📣 <b>Опубликовать сейчас</b>\n\n"
            "Выпуск выйдет немедленно и не станет ждать своего часа. "
            "Пропущенное утро иначе до завтра не вернуть.")

# Теннис живёт не только слотами: чемпион, нарезки и события выходят по
# своему обходу, а не по расписанию выпуска.
TENNIS_HEAD = ("🎾 <b>Теннис</b>\n\n"
               "Это выходит само, когда появляется повод. Кнопки — чтобы "
               "не ждать обхода.")

SETTINGS_HEAD = ("⚙️ <b>Куда и чем</b>\n\n"
                 "Каналы, ссылки и слежение. Показывает, что задано "
                 "сейчас; менять по-прежнему командой — адрес руками "
                 "не наберёшь кнопкой.")


def _rows(pairs) -> list:
    return [[InlineKeyboardButton(text=text, callback_data=data)]
            for text, data in pairs]


def menu_kb() -> InlineKeyboardMarkup:
    rows = _rows([
        ("📋 Что выйдет сегодня", "own_today"),
        ("📣 Опубликовать сейчас", "own_pub"),
        ("🗓 Расписание выпуска", "own_plan"),
        ("📅 Посты по расписанию", "timed_home"),
        ("🌳 Разборы вопросами", "own_trees"),
        ("🎾 Теннис", "own_tennis"),
        ("🏛 Пальмира: кого объявили", "pal_home"),
        ("🏆 Конкурс", "konk_home"),
        ("💸 Мои деньги", "mn_home"),
        ("💳 График платежей", "bill_home"),
        ("🧩 Что показывать в меню", "own_menu_show"),
        ("📂 Материалы: править и удалять", "admin_content"),
        ("🖼 Картины", "admin_art"),
        ("📚 Книги", "admin_books"),
        ("🗓 План публикаций", "admin_plan"),
        ("📦 Запасы содержимого", "planstock"),
        ("⚙️ Куда и чем", "own_set"),
        ("🛠 Остальное служебное", "admin_panel"),
    ])
    rows.append([InlineKeyboardButton(text="⇦ В главное меню",
                                      callback_data="go_home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def pub_kb() -> InlineKeyboardMarkup:
    import digest
    pairs = []
    for _, slot, _ in digest.schedule_now():
        title = digest.SLOT_TITLES.get(slot, slot)
        pairs.append((title, f"ownpub_{slot}"))
    rows = _rows(pairs)
    rows.append([InlineKeyboardButton(text="⏸ Убрать разделы из сетки",
                                      callback_data="own_pause")])
    rows.append([InlineKeyboardButton(text="⇦ Назад", callback_data="own_menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def pause_kb() -> InlineKeyboardMarkup:
    """Разделы с отметкой паузы. Нажатие переключает.

    Состояние написано на самой кнопке, а не рядом в тексте: экран
    переcобирается после каждого нажатия, и подпись, живущая отдельно от
    кнопки, разошлась бы с ней на первом же промахе.
    """
    import digest
    off = await digest.paused_slots()
    pairs = []
    for _, slot, _ in digest.SCHEDULE:
        title = digest.SLOT_TITLES.get(slot, slot)
        mark = "⏸ " if slot in off else ""
        pairs.append((f"{mark}{title}", f"ownoff_{slot}"))
    rows = _rows(pairs)
    rows.append([InlineKeyboardButton(text="⇦ Назад", callback_data="own_pub")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def tennis_kb() -> InlineKeyboardMarkup:
    rows = _rows([
        ("🏆 Чемпион турнира", "ownt_champion"),
        ("🎬 Нарезки матчей", "ownt_highlights"),
        ("⚡️ Громкие события", "ownt_events"),
        ("👀 Проверить чужие каналы", "ownt_watch"),
    ])
    rows.append([InlineKeyboardButton(text="⇦ Назад", callback_data="own_menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _allowed(call: CallbackQuery) -> bool:
    """Права проверяются заново на каждом экране.

    Кнопку рисуем только владелице, но нажатие приходит от кого угодно:
    callback_data видно в клиенте, и повторить её ничего не стоит.
    """
    if config.is_admin(call.from_user.id):
        return True
    await call.answer()
    return False


@router.message(F.text.regexp(r"^/(управление|owner)\b"))
async def owner_command(message: Message):
    if not config.is_admin(message.from_user.id):
        return
    await message.answer(HOME, reply_markup=menu_kb())


@router.callback_query(F.data == "own_menu")
async def open_menu(call: CallbackQuery):
    if not await _allowed(call):
        return
    await call.answer()
    await screens.show(call, HOME, reply_markup=menu_kb())


TODAY_HEAD = ("📋 <b>Что выйдет сегодня</b>\n\n"
              "Нажмите на строку — откроется сам материал: текст, "
              "фотография, правка, удаление.")


async def _today_lines():
    """[(подпись кнопки, callback)] и текст экрана.

    Выбор делается ровно так же, как при публикации: очередь раздела,
    первый, кто собирается и проходит проверку готовности. Иначе экран
    показывал бы одно, а в канал уходило другое.
    """
    import database
    import digest

    today = (await digest._local_now()).strftime("%Y-%m-%d")
    lines, buttons, taken = [], [], set()
    for at, slot, _ in digest.schedule_now():
        title = digest.SLOT_TITLES.get(slot, slot)
        section = digest.SLOT_SECTION.get(slot)

        # Что уже вышло, а что промолчало и почему. Галочка отвечает на
        # «вышло ли», причина — на «почему нет», и второй вопрос
        # задаётся чаще: раздел пропадает молча, и со стороны это
        # неотличимо от поломки.
        done = await database.get_setting(f"digest_slot_{slot}") == today
        why_day, why = await digest.slot_outcome(slot)
        mark = "✅" if done else ("⚠️" if why_day == today else "⬜️")
        if not done and why_day == today:
            lines.append(f"{mark} {at} — {title}: "
                         f"<i>{html.escape(why[:90])}</i>")
            continue

        if slot == "art":
            work = await database.art_next_unannounced()
            name = (work or {}).get("title")
            lines.append(f"{at} — {title}: "
                         + (html.escape(str(name)) if name
                            else "<i>все работы показаны</i>"))
            continue

        if not section:
            # Утро, итоги, расписание, задача и спортивный факт собираются
            # в момент выхода: показывать заранее нечего.
            lines.append(f"{at} — {title} <i>(по факту дня)</i>")
            continue

        picked = None
        for candidate in await database.next_candidates(section, limit=40):
            if (section, candidate) in taken:
                continue
            built = await digest._build(section, candidate)
            if not built or digest.readiness(section, built):
                continue
            taken.add((section, candidate))
            picked = (candidate, (built[0] or "")[:46])
            break

        if not picked:
            lines.append(f"{at} — {title}: <i>нечего</i>")
            continue
        item_id, name = picked
        lines.append(f"{at} — {title}: {html.escape(name)}")
        buttons.append((f"{at} · {name[:34]}", f"ce_open_{section}_{item_id}"))

    # Разбор, собранный и ждущий вашего слова. Про него бот пишет один
    # раз на черновик — и если то сообщение потерялось в переписке, о
    # нём больше ничего не напомнит: кнопка «Как это касается меня» под
    # постом просто не появляется, а в разделе вместо генетики
    # предлагаются соседние темы.
    try:
        import tree
        for kind, meta in tree.KINDS.items():
            if await tree.tree("live", kind):
                continue
            draft = await tree.tree("draft", kind)
            if not (draft or {}).get("trees"):
                continue
            lines.append(f"🌳 {meta['title']}: разбор собран, "
                         f"<b>людям не виден</b>")
            buttons.append((f"✅ Показать людям: {meta['title']}",
                            f"trpub_{kind}"))
    except Exception as e:
        logging.warning(f"Про черновики разборов не узнали: {e}")

    return lines, buttons


@router.callback_query(F.data == "own_today")
async def open_today(call: CallbackQuery):
    if not await _allowed(call):
        return
    await call.answer("Собираю…")
    try:
        lines, buttons = await _today_lines()
    except Exception as e:
        logging.error(f"Управление: что выйдет сегодня — {e}")
        await screens.show(call, f"Не собралось: {html.escape(str(e))}")
        return
    rows = _rows(buttons)
    rows.append([InlineKeyboardButton(text="⇦ Назад", callback_data="own_menu")])
    await screens.show(call, 
        TODAY_HEAD + "\n\n" + "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data == "own_pub")
async def open_pub(call: CallbackQuery):
    if not await _allowed(call):
        return
    await call.answer()
    await screens.show(call, PUB_HEAD, reply_markup=pub_kb())


PAUSE_HEAD = ("⏸ <b>Убрать разделы из сетки</b>\n\n"
              "Отмеченные не выходят сами. Это не удаление: кнопка "
              "«Опубликовать сейчас» выпустит такой раздел всё равно, "
              "и вернуть его в сетку — то же нажатие.\n\n"
              "Нужно, когда в канале идёт большое событие и остальное "
              "ему мешает.")


@router.callback_query(F.data == "own_pause")
async def open_pause(call: CallbackQuery):
    if not await _allowed(call):
        return
    await call.answer()
    await screens.show(call, PAUSE_HEAD, reply_markup=await pause_kb())


@router.callback_query(F.data.startswith("ownoff_"))
async def flip_pause(call: CallbackQuery):
    """Переключить паузу раздела."""
    if not await _allowed(call):
        return
    slot = call.data[len("ownoff_"):]
    import digest
    if slot not in [s for _, s, _ in digest.SCHEDULE]:
        await call.answer()
        return
    off = await digest.toggle_pause(slot)
    title = digest.SLOT_TITLES.get(slot, slot)
    await call.answer("Убрано из сетки" if off else "Вернула в сетку")
    # Правим ту же клавиатуру, а не шлём новую: иначе после пяти
    # переключений экран пять раз лежит в переписке, и какой из них
    # сейчас верный — неясно.
    try:
        await call.message.edit_reply_markup(reply_markup=await pause_kb())
    except Exception as e:
        logging.warning(f"Экран паузы не перерисовался: {e}")
        await screens.show(call, PAUSE_HEAD, reply_markup=await pause_kb())
    logging.info(f"Раздел {title}: {'пауза' if off else 'в сетке'}")


@router.callback_query(F.data.startswith("ownpub_"))
async def run_slot(call: CallbackQuery, bot: Bot):
    """Выпустить раздел немедленно"""
    if not await _allowed(call):
        return
    slot = call.data[len("ownpub_"):]
    import digest
    if slot not in [s for _, s, _ in digest.SCHEDULE]:
        await call.answer()
        return
    await call.answer("Выпускаю…")
    try:
        result = await digest.publish_slot(bot, slot)
    except Exception as e:
        logging.error(f"Управление: слот {slot} не вышел: {e}")
        result = f"ошибка: {e}"
    title = digest.SLOT_TITLES.get(slot, slot)
    await screens.show(call, 
        f"{title}\n\n{html.escape(str(result))}", reply_markup=pub_kb())


@router.callback_query(F.data == "own_tennis")
async def open_tennis(call: CallbackQuery):
    if not await _allowed(call):
        return
    await call.answer()
    await screens.show(call, TENNIS_HEAD, reply_markup=tennis_kb())


@router.callback_query(F.data.startswith("ownt_"))
async def run_tennis(call: CallbackQuery, bot: Bot):
    """Теннисные обходы вручную"""
    if not await _allowed(call):
        return
    what = call.data[len("ownt_"):]
    await call.answer("Проверяю…")
    import digest
    chat, thread = await digest._target()
    try:
        if what == "watch":
            import tg_watch
            result = await tg_watch.check(bot)
        elif not chat:
            result = "канал не задан"
        elif what == "champion":
            import tennis_champion
            result = await tennis_champion.publish(bot, chat, thread)
        elif what == "highlights":
            import tennis_highlights
            result = await tennis_highlights.publish(bot, chat, thread)
        elif what == "events":
            import tennis_alerts
            result = await tennis_alerts.publish_events(bot, chat, thread)
        else:
            return
    except Exception as e:
        logging.error(f"Управление: теннис {what} — {e}")
        result = f"ошибка: {e}"
    await screens.show(call, f"🎾 {html.escape(str(result))}",
                              reply_markup=tennis_kb())


@router.callback_query(F.data == "own_set")
async def open_settings(call: CallbackQuery):
    """Что куда настроено. Показ, а не правка: адрес кнопкой не наберёшь."""
    if not await _allowed(call):
        return
    await call.answer()
    import database
    import digest

    async def shown(key: str) -> str:
        value = (await database.get_setting(key) or "").strip()
        return f"<code>{html.escape(value[:80])}</code>" if value else "—"

    lines = [SETTINGS_HEAD, ""]
    chat, thread = await digest._target()
    lines.append(f"Канал журнала: <code>{chat or '—'}</code>")
    lines.append(f"Канал картин: {await shown('art_channel')}")
    lines.append(f"Канал путешествий: {await shown('travel_channel')}")
    lines.append(f"Сайт художника: {await shown('art_site_url')}")
    lines.append(f"Слежу за каналами: {await shown('tg_watch_list')}")
    lines.append("")
    lines.append("<code>/art_site</code> · <code>/travel_channel</code> · "
                 "<code>/watch</code> · <code>/digest shop</code>")
    rows = [[InlineKeyboardButton(text="⇦ Назад", callback_data="own_menu")]]
    await screens.show(call, "\n".join(lines),
                              reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


# ───────────────── что показывать в главном меню ─────────────────
#
# Раздел, который не готов или больше не нужен, раньше убирался только
# правкой кода. Это значит, что он висел в меню до следующего деплоя —
# и человек нажимал на пустоту.
#
# Прячем, а не удаляем: содержимое остаётся на месте, кнопка просто не
# рисуется. Вернуть — то же нажатие.

MENU_KEY = "menu_hidden"

SHOW_HEAD = ("🧩 <b>Что показывать в меню</b>\n\n"
             "Нажатие прячет раздел или возвращает его. Спрятанный "
             "раздел исчезает из меню и не открывается по старой "
             "кнопке из переписки.\n\n"
             "Содержимое не удаляется — его просто не видно.")


async def load_hidden() -> None:
    """Поднять список спрятанного при старте бота"""
    import inline_kb
    raw = await database.get_setting(MENU_KEY) or ""
    inline_kb.set_hidden([x for x in raw.split(",") if x])


async def _save_hidden() -> None:
    import inline_kb
    await database.set_setting(MENU_KEY, ",".join(sorted(inline_kb.HIDDEN)))


def show_kb() -> InlineKeyboardMarkup:
    import inline_kb
    rows = []
    for code, title in inline_kb.HIDEABLE.items():
        mark = "🚫" if code in inline_kb.HIDDEN else "✅"
        rows.append([InlineKeyboardButton(text=f"{mark} {title}",
                                          callback_data=f"ownshow_{code}")])
    rows.append([InlineKeyboardButton(text="⇦ Назад",
                                      callback_data="own_menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data == "own_menu_show")
async def open_show(call: CallbackQuery):
    if not await _allowed(call):
        return
    await call.answer()
    await screens.show(call, SHOW_HEAD, reply_markup=show_kb())


@router.callback_query(F.data.startswith("ownshow_"))
async def toggle_show(call: CallbackQuery):
    if not await _allowed(call):
        return
    import inline_kb
    code = call.data[len("ownshow_"):]
    if code not in inline_kb.HIDEABLE:
        await call.answer()
        return
    if code in inline_kb.HIDDEN:
        inline_kb.HIDDEN.discard(code)
        said = "показываю"
    else:
        inline_kb.HIDDEN.add(code)
        said = "спрятан"
    await _save_hidden()
    await call.answer(f"{inline_kb.HIDEABLE[code]} — {said}")
    try:
        await call.message.edit_reply_markup(reply_markup=show_kb())
    except Exception as e:
        logging.info(f"Меню: клавиатура не перерисовалась — {e}")


# ───────────────── расписание и темы выпуска ─────────────────
#
# Раньше время выхода жило только в коде, а пауза раздела — в настройке,
# но дотянуться до неё можно было лишь командой. Теперь обе вещи здесь и
# обе кнопками.
#
# Расписание в коде остаётся значением по умолчанию: пустая настройка
# означает «как в сетке», а не «не выходит». Сбросить время — значит
# вернуться к сетке, а не потерять раздел.

TIME_RE = re.compile(r"^([01]?\d|2[0-3])[:.\s]([0-5]\d)$")

PLAN_HEAD = ("🗓 <b>Расписание выпуска</b>\n\n"
             "⏸ — раздел на паузе: по расписанию не выходит, но кнопкой "
             "«Опубликовать сейчас» выпускается.\n\n"
             "Нажмите на строку, чтобы поменять время или снять паузу.")


class Planning(StatesGroup):
    waiting_time = State()


async def load_times() -> None:
    """Поднять назначенное время при старте бота"""
    import json
    import digest
    raw = await database.get_setting(digest.TIMES_KEY) or ""
    if not raw:
        return
    try:
        digest.set_times(json.loads(raw))
    except Exception as e:
        logging.error(f"Расписание выпуска не прочиталось: {e}")


async def _save_times() -> None:
    import json
    import digest
    await database.set_setting(digest.TIMES_KEY,
                               json.dumps(digest.TIMES, ensure_ascii=False))


async def plan_kb() -> InlineKeyboardMarkup:
    import digest
    off = await digest.paused_slots()
    rows = []
    for at, slot, _ in digest.schedule_now():
        title = digest.SLOT_TITLES.get(slot, slot)
        mark = "⏸" if slot in off else "🟢"
        moved = "•" if slot in digest.TIMES else " "
        rows.append([InlineKeyboardButton(
            text=f"{mark} {at}{moved} {title[:26]}",
            callback_data=f"ownplan_{slot}")])
    rows.append([InlineKeyboardButton(text="⇦ Назад", callback_data="own_menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data == "own_plan")
async def open_plan(call: CallbackQuery):
    if not await _allowed(call):
        return
    await call.answer()
    await screens.show(call, PLAN_HEAD, reply_markup=await plan_kb())


@router.callback_query(F.data.startswith("ownplan_"))
async def one_slot(call: CallbackQuery):
    if not await _allowed(call):
        return
    import digest
    slot = call.data[len("ownplan_"):]
    known = {s: at for at, s, _ in digest.schedule_now()}
    if slot not in known:
        await call.answer()
        return
    await call.answer()
    off = slot in await digest.paused_slots()
    title = digest.SLOT_TITLES.get(slot, slot)
    lines = [f"<b>{html.escape(title)}</b>", f"Выходит в {known[slot]}"]
    if slot in digest.TIMES:
        base = next(at for at, s, _ in digest.SCHEDULE if s == slot)
        lines.append(f"<i>в сетке было {base}</i>")
    if off:
        lines.append("<i>на паузе — по расписанию не выходит</i>")
    rows = _rows([
        ("▶️ Вернуть в расписание" if off else "⏸ Поставить на паузу",
         f"ownpause_{slot}"),
        ("🕘 Изменить время", f"owntime_{slot}"),
    ])
    if slot in digest.TIMES:
        rows += _rows([("↩️ Вернуть время из сетки", f"ownreset_{slot}")])
    rows.append([InlineKeyboardButton(text="⇦ К расписанию",
                                      callback_data="own_plan")])
    await screens.show(call, "\n".join(lines),
                              reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.startswith("ownpause_"))
async def toggle_pause(call: CallbackQuery):
    if not await _allowed(call):
        return
    import digest
    slot = call.data[len("ownpause_"):]
    now_off = await digest.toggle_pause(slot)
    await call.answer("На паузе" if now_off else "В расписании")
    title = digest.SLOT_TITLES.get(slot, slot)
    await screens.show(call, 
        f"{html.escape(title)} — "
        + ("на паузе. Кнопкой «Опубликовать сейчас» выйдет всё равно."
           if now_off else "снова выходит по расписанию."),
        reply_markup=await plan_kb())


@router.callback_query(F.data.startswith("owntime_"))
async def ask_time(call: CallbackQuery, state: FSMContext):
    if not await _allowed(call):
        return
    await call.answer()
    slot = call.data[len("owntime_"):]
    await state.set_state(Planning.waiting_time)
    await state.update_data(plan_slot=slot)
    await screens.show(call, 
        "🕘 Во сколько выпускать? Часы и минуты: <code>09:15</code>.\n\n"
        "Время местное — то же, по которому живёт весь выпуск.")


@router.message(Planning.waiting_time)
async def take_time(message: Message, state: FSMContext):
    if not config.is_admin(message.from_user.id):
        return
    import digest
    found = TIME_RE.match((message.text or "").strip())
    if not found:
        await message.answer("Не разобрала. Нужно так: <code>09:15</code>")
        return
    data = await state.get_data()
    await state.clear()
    slot = data.get("plan_slot")
    if slot not in {s for _, s, _ in digest.SCHEDULE}:
        await message.answer("Раздела нет.", reply_markup=await plan_kb())
        return
    digest.TIMES[slot] = f"{int(found.group(1)):02d}:{found.group(2)}"
    await _save_times()
    await message.answer(
        f"✅ {html.escape(digest.SLOT_TITLES.get(slot, slot))} — "
        f"в {digest.TIMES[slot]}.\n\n"
        "<i>На выходных утренний блок по-прежнему уезжает на час позже.</i>",
        reply_markup=await plan_kb())


@router.callback_query(F.data.startswith("ownreset_"))
async def reset_time(call: CallbackQuery):
    if not await _allowed(call):
        return
    import digest
    slot = call.data[len("ownreset_"):]
    digest.TIMES.pop(slot, None)
    await _save_times()
    await call.answer("Как в сетке")
    await screens.show(call, 
        f"↩️ {html.escape(digest.SLOT_TITLES.get(slot, slot))} — "
        "время из сетки.", reply_markup=await plan_kb())


# ───────────────────── разборы вопросами ─────────────────────
#
# Экономика собирается из новостей дня и потому есть всегда. Генетика
# собирается из статей раздела — и если их нет, разбора нет тоже, а
# снаружи это выглядит как «генетика не про генетику».
#
# Причину знает сборка: она возвращает её словами. Раньше увидеть эти
# слова можно было только командой, и раздел молчал месяцами.

TREES_HEAD = ("🌳 <b>Разборы вопросами</b>\n\n"
              "«Как это касается меня» под постом появляется только у "
              "опубликованного разбора. Пока он черновик, кнопки нет.")


async def trees_kb() -> InlineKeyboardMarkup:
    import tree
    rows = []
    for kind, meta in tree.KINDS.items():
        live = (await tree.tree("live", kind) or {}).get("trees") or {}
        draft = (await tree.tree("draft", kind) or {}).get("trees") or {}
        if live:
            mark = f"✅ {len(live)} тем"
        elif draft:
            mark = f"📝 черновик, {len(draft)} тем"
        else:
            mark = "— пусто"
        rows.append([InlineKeyboardButton(
            text=f"{meta['title']} · {mark}",
            callback_data=f"owntree_{kind}")])
    rows.append([InlineKeyboardButton(text="⇦ Назад", callback_data="own_menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data == "own_trees")
async def open_trees(call: CallbackQuery):
    if not await _allowed(call):
        return
    await call.answer()
    await screens.show(call, TREES_HEAD, reply_markup=await trees_kb())


@router.callback_query(F.data.regexp(r"^owntree_[a-z]$"))
async def one_tree(call: CallbackQuery):
    if not await _allowed(call):
        return
    import tree
    kind = call.data[len("owntree_"):]
    if kind not in tree.KINDS:
        await call.answer()
        return
    await call.answer()
    meta = tree.KINDS[kind]
    live = (await tree.tree("live", kind) or {}).get("trees") or {}
    draft = (await tree.tree("draft", kind) or {}).get("trees") or {}

    lines = [f"🌳 <b>{meta['title']}</b>", ""]
    lines.append(f"Людям видно: <b>{len(live)}</b> тем"
                 if live else "Людям <b>не видно ничего</b>")
    if draft:
        lines.append(f"Черновик: {len(draft)} тем")
    lines.append("")
    lines.append("Собирается из статей раздела." if meta.get("articles")
                 else "Собирается из новостей дня.")

    # Из чего собрана тема. Без этого на «тема непонятно откуда»
    # ответить нечем: заголовки дня к вечеру уже другие, и проверить
    # разбор задним числом не по чему.
    recent = draft or live
    whole = (await tree.tree("draft", kind) if draft
             else await tree.tree("live", kind)) or {}
    if recent:
        lines.append("")
        lines.append("Темы: " + ", ".join(
            html.escape(str(b.get("title") or key))
            for key, b in list(recent.items())[:6]))
    if whole.get("built_at"):
        lines.append(f"Собрано: {html.escape(whole['built_at'])}")
    if whole.get("from"):
        lines.append("")
        lines.append("<i>Из этих заголовков:</i>\n<blockquote expandable>"
                     + html.escape(whole["from"]) + "</blockquote>")

    rows = _rows([("🔄 Собрать заново", f"owntbuild_{kind}")])
    if draft:
        rows += _rows([("👁 Посмотреть черновик", f"owntdraft_{kind}"),
                       ("✅ Показать людям", f"trpub_{kind}")])
    rows.append([InlineKeyboardButton(text="⇦ К разборам",
                                      callback_data="own_trees")])
    await screens.show(call, "\n".join(lines),
                              reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.startswith("owntbuild_"))
async def build_tree(call: CallbackQuery):
    """Собрать черновик и сказать словами, если не вышло."""
    if not await _allowed(call):
        return
    import tree
    kind = call.data[len("owntbuild_"):]
    if kind not in tree.KINDS:
        await call.answer()
        return
    await call.answer("Собираю…")
    await screens.show(call, "🌳 Собираю, это занимает полминуты…")
    try:
        data, problem = await tree.build(kind)
    except Exception as e:
        logging.error(f"Разбор {kind} не собрался: {e}")
        problem, data = f"{type(e).__name__}: {e}", {}
    if problem:
        await screens.show(call, 
            f"⚠️ <b>Не собралось</b>\n\n{html.escape(str(problem))}",
            reply_markup=await trees_kb())
        return
    await tree.save_tree(data, "draft", kind)
    trees = data.get("trees") or {}
    nodes = sum(len(b.get("nodes") or {}) for b in trees.values())
    await screens.show(call, 
        f"✅ Собрано: тем {len(trees)}, узлов {nodes}. Людям пока не видно.",
        reply_markup=await trees_kb())


@router.callback_query(F.data.startswith("owntdraft_"))
async def show_draft(call: CallbackQuery):
    if not await _allowed(call):
        return
    import tree
    kind = call.data[len("owntdraft_"):]
    if kind not in tree.KINDS:
        await call.answer()
        return
    await call.answer()
    await tree.show_list(call.message, kind, draft=True)
