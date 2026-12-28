# public.py — граница между каналом и личкой.
#
# Кнопка, нажатая под постом в канале, приходит в бота вместе с самим
# постом: call.message — это опубликованное сообщение, а не переписка с
# человеком. Дальше обработчик делает привычное message.answer(...) — и
# ответ уходит туда же, в канал, на глазах у всех подписчиков.
#
# Так утекло меню: кнопка «Как это касается меня» под утренним выпуском
# вызывала список разборов, и он печатался прямо в «Акценте».
#
# Хуже другое. Шаг разбора идёт через edit_text, а если правка не
# вышла — через delete. И то и другое применяется к call.message, то
# есть к опубликованному посту: любой читатель мог переписать или
# стереть выпуск в канале.
#
# Поэтому правило обратное привычному: в публичном чате запрещено всё,
# кроме названного здесь поимённо. Обработчик, написанный завтра, по
# умолчанию окажется закрытым — а не открытым, как вышло с деревом.
#
# Разрешены только те кнопки, которые задуманы под постом и ничего в
# чужой чат не пишут: они отвечают окошком и перерисовывают свою же
# разметку.
#
#   vote_   — отклик под новостью: счётчик на самой кнопке.
#   pz_     — задача дня: вердикт в окошке, разбор приходит в личку.
#   xo_     — крестики-нолики: игра в чате и есть смысл затеи.
#   ck_     — шашки: то же самое, доска на двоих.
#   tmatch_ — «напомнить о матче»: число на кнопке и письмо в личку.
#   tmute_  — то же наоборот, снять напоминание.
#   tpick_  — прогноз: проценты на кнопке, мнение в окошке.
#
# Теннисные кнопки сначала были закрыты заодно со всеми, и это оказалось
# ошибкой: они и были задуманы под постом. Нажатие отмечалось числом на
# кнопке, а подтверждение приходило в личку — ровно то поведение, ради
# которого всё строилось. Закрыв их, я заменил его окошком «открыла у
# вас в личке» и второй кнопкой, которую надо нажать ещё раз. Кто не
# нажимал второй раз — не подписывался вовсе и не получал ни ссылки на
# трансляцию, ни итога матча.
#
# Правило они не нарушают: в канал не пишут, правят только своё число.
# Проверено не на слово — урезанием ниже.
#
# Всё остальное открывается у человека в личке — там же, где он и
# ожидал это увидеть.
import logging

#   drjoin_ — «Участвовать» в конкурсе: запись в участники и ответ в
#             личку. В канале не видно ни кто нажал, ни сколько их —
#             остальные кнопки конкурса сюда не входят намеренно, они
#             служебные и живут только у владелицы.
#   twatch_ — «Перейти к просмотрам»: список уходит в личку, в канале
#             не видно ни кто нажал, ни что он смотрит.
PUBLIC_OK = ("vote_", "pz_", "xo_", "xoi_", "ck_", "cki_", "tmatch_", "tmute_", "tpick_",
             "tshow_",
             "drjoin_", "twatch_")

# Текст окошка, когда в личку написать не удалось: человек не начинал
# с ботом разговор, и Telegram не даёт написать первым.
CLOSED = ("Это открывается в личке с ботом.\n\n"
          "Напишите ему — и нажмите снова.")
MOVED = "Открыла у вас в личке — чтобы не мешать остальным в канале."

LEAD = ("Вы нажали кнопку в канале. Отвечаю здесь: в канале это увидели "
        "бы все подписчики.")

# Кнопки, под которыми нет ничего, кроме списка тем: их содержимое
# можно прислать первым же сообщением в личку, не спрашивая второго
# нажатия. Имена старые — они стоят под давно вышедшими постами и
# останутся там навсегда.
OPEN_DIRECT = {"learn_open", "tree_open", "eco_open"}
BLOCKED_POPUP = "Здесь это не открывается. Напишите боту — отвечу лично."

# Служебное в общем чате не показывается никому, включая владелицу:
# её команда, набранная в группе, печатает списки там же, где стоят
# читатели. Чтобы подключить чат, нужен его номер — его и присылаем
# в личку, а сама команда выполняется оттуда.
OWNER_HINT = ("Служебное в общий чат не выходит — его видно всем, кто "
              "туда зашёл.\n\nНомер этого чата: <code>{chat_id}</code>\n"
              "Команду наберите здесь, в личке.")


def allowed(data: str) -> bool:
    """Можно ли этой кнопке работать под постом"""
    return bool(data) and data.startswith(PUBLIC_OK)


# ---------------------------------------------------------------------
# ПРАВИЛО, КОТОРОЕ НЕЛЬЗЯ ОБОЙТИ ПО ЗАБЫВЧИВОСТИ
# ---------------------------------------------------------------------
#
# Список разрешённых кнопок — всё ещё договорённость: тот, кто завтра
# добавит в задачу дня строчку message.answer(...), напишет в канал, и
# список ему не помешает. Договорённость держится на памяти, а память
# и подвела в прошлый раз.
#
# Поэтому обработчику в общем чате пост выдаётся не целиком. Всё, чем
# можно написать, ответить, переслать или стереть, закрыто на уровне
# самого объекта. Открыта ровно одна вещь — перерисовать свою же
# разметку: на ней держатся счётчик отклика и счётчик ответов.
#
# Попытка написать в канал не проходит молча: она падает с ошибкой и
# уходит в лог с именем кнопки. Это сигнал, что появился обработчик,
# который считает канал своим чатом.

WRITES = ("answer", "reply", "send", "edit", "delete", "forward", "copy",
          "pin", "unpin")
KEEP = ("edit_reply_markup",)   # счётчик на кнопке — часть самого поста


class PublicWrite(RuntimeError):
    """Обработчик попытался написать в общий чат"""


class Guarded:
    """Пост, выданный обработчику в руки, но не целиком.

    Не «обработчик не должен писать в канал», а «обработчик не может
    писать в канал». Разница видна ровно тогда, когда кто-то забудет
    правило — то есть однажды обязательно.
    """

    def __init__(self, real, why: str = ""):
        object.__setattr__(self, "_real", real)
        object.__setattr__(self, "_why", why)

    def __getattr__(self, name):
        real = object.__getattribute__(self, "_real")
        value = getattr(real, name)
        if name in KEEP or not callable(value) or not name.startswith(WRITES):
            return value

        why = object.__getattribute__(self, "_why")

        async def refuse(*args, **kwargs):
            logging.error(
                f"Публичный чат: обработчик «{why}» попытался вызвать "
                f"{name}() под постом. Личный ответ в общий чат не уходит.")
            raise PublicWrite(name)

        return refuse


class GuardedBot(Guarded):
    """Бот, которому закрыт путь в один конкретный чат.

    Обработчик пишет человеку в личку сколько угодно — это и есть то,
    чего от него ждут. Закрыт только адрес общего чата, откуда пришло
    нажатие.
    """

    def __init__(self, real, chat_id, why: str = ""):
        super().__init__(real, why)
        object.__setattr__(self, "_chat_id", chat_id)

    def __getattr__(self, name):
        real = object.__getattribute__(self, "_real")
        value = getattr(real, name)
        if not callable(value) or not name.startswith(WRITES):
            return value

        chat_id = object.__getattribute__(self, "_chat_id")
        why = object.__getattribute__(self, "_why")

        async def checked(*args, **kwargs):
            target = kwargs.get("chat_id", args[0] if args else None)
            if target == chat_id:
                logging.error(
                    f"Публичный чат: обработчик «{why}» попытался вызвать "
                    f"{name}() прямо в общий чат.")
                raise PublicWrite(name)
            return await value(*args, **kwargs)

        return checked


def narrowed(event):
    """Нажатие в общем чате, урезанное до того, что ему можно.

    Сам объект нажатия не трогаем: call.answer — это окошко у того, кто
    нажал, его никто другой не видит.
    """
    chat_id = getattr(getattr(event.message, "chat", None), "id", None)
    return _Call(event,
                 Guarded(event.message, event.data),
                 GuardedBot(event.bot, chat_id, event.data))


class _Call:
    """Нажатие, у которого пост и бот уже урезаны"""

    def __init__(self, real, message, bot):
        object.__setattr__(self, "_real", real)
        object.__setattr__(self, "_why", getattr(real, "data", ""))
        object.__setattr__(self, "_message", message)
        object.__setattr__(self, "_bot", bot)

    def __getattr__(self, name):
        if name == "message":
            return object.__getattribute__(self, "_message")
        if name == "bot":
            return object.__getattribute__(self, "_bot")
        real = object.__getattribute__(self, "_real")
        # answer — окошко у нажавшего, а не сообщение в чат.
        return getattr(real, name)


def is_private(event) -> bool:
    """Нажатие пришло из переписки с человеком, а не из канала.

    Сообщения нет вовсе — это инлайн-режим: поле живёт в чужом чате,
    своего чата у него нет и утечь ответу некуда.
    """
    message = getattr(event, "message", None)
    if message is None:
        return True
    chat = getattr(message, "chat", None)
    return getattr(chat, "type", "private") == "private"


def button_of(markup, data: str):
    """Надпись на кнопке, которую нажали.

    Нужна, чтобы в личке предложить ровно ту же кнопку: человек узнаёт
    её и понимает, что попал куда хотел, а не в случайное меню.
    """
    for row in getattr(markup, "inline_keyboard", None) or []:
        for button in row:
            if getattr(button, "callback_data", None) == data:
                return getattr(button, "text", "") or "Открыть"
    return "Открыть"


async def keep_private(handler, event, data):
    """Не пускать личный ответ в общий чат.

    Обработчик в публичном чате не запускается вовсе — иначе он успеет
    написать в канал раньше, чем мы поймём, что он это сделал.

    Вместо этого человеку в личку уходит та же кнопка. Нажатие в личке
    приходит обычным путём, и обработчик отрабатывает там, где и должен
    был: ничего не зная про эту подмену.
    """
    if is_private(event):
        return await handler(event, data)

    if allowed(event.data):
        # Разрешённой кнопке пост выдаётся урезанным: написать в канал
        # она не может, даже если однажды попробует.
        try:
            return await handler(narrowed(event), data)
        except PublicWrite:
            await event.answer(BLOCKED_POPUP, show_alert=True)
            return None

    from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

    # Разбор открываем сразу, без промежуточного шага.
    #
    # Было так: человек нажимал «Как это касается меня» под постом,
    # получал в личку «вы нажали кнопку в канале» и ту же кнопку ещё
    # раз. Фраза ничего не объясняла, а второе нажатие теряло половину
    # пришедших. Своего чата у этих кнопок нет, писать им некуда — так
    # пусть первым, что человек увидит в переписке, будет сам список
    # тем, а не рассказ о том, почему он здесь.
    if event.data in OPEN_DIRECT or event.data.startswith("learn_"):
        import tree
        kind = event.data[len("learn_"):] if event.data.startswith("learn_") \
            else tree.ALL
        if await tree.open_in_private(event.bot, event.from_user.id,
                                      kind or tree.ALL):
            import common
            url = await common.deep_link("open", event.bot)
            await event.answer(url=url) if url else await event.answer(MOVED)
            return None

    label = button_of(getattr(event.message, "reply_markup", None), event.data)
    try:
        await event.bot.send_message(
            event.from_user.id, LEAD,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=label,
                                     callback_data=event.data)]]))
        opened = True
    except Exception as e:
        # Не писал боту — Telegram не даёт написать первым. Ссылка
        # всё равно нужна: по ней он туда и попадёт, а кнопка придёт
        # следующим нажатием.
        logging.info(f"Кнопка из канала: личка закрыта ({e})")
        opened = False

    # ОТКРЫВАЕМ БОТА, А НЕ РАССКАЗЫВАЕМ ПРО НЕГО. Раньше здесь всплывало
    # «Открыла у вас в личке», и человек должен был сам туда пойти —
    # половина не шла. Telegram разрешает ответить на нажатие ссылкой,
    # и одно касание приводит его прямо в переписку.
    #
    # Это чинит ВСЕ кнопки сразу: и «Как это касается меня» под
    # новостями и генетикой, и всё, что появится потом.
    import common
    url = await common.deep_link("open", event.bot)
    if url:
        await event.answer(url=url)
        return None

    await event.answer(MOVED if opened else CLOSED, show_alert=True)
    return None


async def commands_stay_private(handler, event, data):
    """Команды в общем чате не выполняются ни для кого.

    Сначала здесь было исключение для владелицы: ей случается
    подключать чат оттуда, где она стоит. Исключение неверное. Ответ на
    её команду печатается в том же чате — то есть служебные списки
    выходят на глаза всем, кто туда зашёл. Право набрать команду и
    право показать ответ при всех — разные вещи.

    Поэтому чат ей нужен не для команды, а для номера. Номер уходит в
    личку, команда набирается там же.
    """
    import config

    text = getattr(event, "text", "") or ""
    chat = getattr(event, "chat", None)
    if getattr(chat, "type", "private") == "private" or not text.startswith("/"):
        return await handler(event, data)

    user = getattr(event, "from_user", None)

    # Одно исключение, и оно вынужденное: «/id» отвечает, в каком чате и
    # в какой теме его набрали. В личке этот ответ бессмыслен — там нет
    # ни чата, ни темы, о которых спрашивают.
    #
    # Правило при этом не нарушено: обработчик ничего не пишет в группу,
    # ответ уходит владелице в личку. Запрещено показывать служебное
    # всем, а не узнавать номер темы.
    # Ровно «/id» или «/id@имя_бота» и ничего больше. «/id something»
    # обработчик всё равно не возьмёт, но пропускать его через границу
    # значит однажды пропустить и то, что возьмёт.
    import re
    if re.fullmatch(r"/id(@\w+)?", text.strip().lower()) \
            and user and config.is_admin(user.id):
        return await handler(event, data)

    if user and config.is_admin(user.id):
        try:
            await event.bot.send_message(
                user.id, OWNER_HINT.format(chat_id=getattr(chat, "id", "?")))
        except Exception as e:
            logging.info(f"Команда в общем чате: личка недоступна ({e})")
    return None
