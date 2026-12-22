# digest.py — публикация материалов бота в канал.
#
# Канал наполняется из того, что уже собрано разделами: генетика, рецепты,
# путешествия. Разделы чередуются, чтобы не выходило три рецепта подряд, а
# опубликованное запоминается — источники о канале ничего не знают и сами
# повторов не отследят.
#
# Цель публикации задаётся настройкой, а не константой: канал может смениться,
# и это не повод трогать код. Пока она пуста, публикация просто не идёт.
import asyncio
import html
import re
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, unquote, urlparse, parse_qs

from aiogram import Router, F, Bot
from aiogram.types import (Message, CallbackQuery, InlineKeyboardMarkup,
                           InlineKeyboardButton)
from aiogram.exceptions import (TelegramForbiddenError, TelegramNetworkError,
                                TelegramRetryAfter)

import config
import database
import flags

router = Router()

# =====================================================================
# СЕТКА ВЕЩАНИЯ
#
# День канала расписан по часам, а не отдан ротации: читатель привыкает
# к тому, что утром новости, а вечером рецепт, и приходит сам. Ротация
# «что-нибудь раз в двенадцать часов» такой привычки не создаёт.
#
# Время местное для читателя, а не для сервера: канал русскоязычный,
# поэтому по умолчанию Москва. Смена часового пояса — настройка, потому
# что каналов будет четыре и у каждого своё утро.
# =====================================================================

SCHEDULE = [
    ("08:00", "morning",  "Доброе утро. Вот что случилось вчера."),
    ("08:30", "politics", None),
    # Медицина идёт сразу за политикой: это тоже новости, и читают их
    # тем же утренним заходом. В одиночестве посреди дня рубрика
    # выглядела вставкой из другого канала.
    ("09:00", "genetics", None),
    # Теннис двумя постами подряд: вчерашние итоги и сегодняшнее
    # расписание. Разносить их по дню незачем — это один разговор.
    ("09:30", "results",  None),
    ("10:00", "tennis",   None),
    ("11:00", "books",    None),
    ("14:30", "puzzle",   None),
    ("16:00", "travel",   None),
    # Картина — вечернее чтение: её смотрят, а не читают, и в середине
    # рабочего дня она пролистывается вместе с новостями. Между
    # путешествиями и спортом остаётся место, где взгляд не занят.
    ("17:30", "art",      None),
    ("19:00", "sport",    None),
    ("19:30", "dinner",   "Приятного вечера."),
]

# На выходных первый выпуск на час позже. В субботу человек не встаёт по
# будильнику, и восемь утра для него — ночь: пост уходит в непрочитанное и
# теряется под тем, что вышло позже. Сдвигаем только утро: остальная сетка
# держит день, и двигать её незачем.
# Двигать одно утро было нельзя: итоги матчей в 08:40 оказались бы раньше
# него и стали бы первым, что человек видит в субботу. Поэтому на час
# уезжает весь утренний блок целиком, порядок внутри дня сохраняется.
# Книги тоже уезжают, хотя утренними не выглядят: без этого в субботу
# расписание тенниса (10:00 + час) встало бы ровно на них, и один из
# двух постов весь день терял бы очередь второму.
WEEKEND_LATER = {"morning": 60, "results": 60, "politics": 60,
                 "genetics": 60, "tennis": 60, "books": 60}


# Своё время выхода, назначенное владелицей. Держим в памяти, а не
# читаем базу: сетка перебирается каждые пять минут и при каждом показе,
# а меняется раз в месяц. Поднимается при старте (owner.load_times) и
# правится кнопкой.
#
# Расписание в коде остаётся: оно — значение по умолчанию. Пустая
# настройка означает «как было», а не «не выходит никогда».
TIMES_KEY = "digest_times"
TIMES = {}


def at_of(slot: str, default_at: str) -> str:
    """Время выхода слота: назначенное либо из сетки в коде"""
    return TIMES.get(slot, default_at)


def set_times(mapping) -> None:
    TIMES.clear()
    TIMES.update({s: t for s, t in (mapping or {}).items()
                  if s in {x[1] for x in SCHEDULE}})


def schedule_now() -> list:
    """Сетка дня с учётом назначенного времени, по возрастанию"""
    return sorted(((at_of(slot, at), slot, greeting)
                   for at, slot, greeting in SCHEDULE), key=lambda x: x[0])


def _slot_at(at: str, slot: str, now) -> tuple:
    """(час, минута) выхода слота с учётом дня недели"""
    hh, mm = (int(x) for x in at_of(slot, at).split(":"))
    if now.weekday() >= 5:                    # суббота и воскресенье
        minutes = hh * 60 + mm + WEEKEND_LATER.get(slot, 0)
        hh, mm = divmod(min(minutes, 23 * 60 + 59), 60)
    return hh, mm


# Фраза дня в утреннем выпуске. Не лозунги про успех: читатель — человек,
# который в восемь утра открывает телефон перед рабочим днём, и бодрый
# плакат его раздражает. Здесь короткие мысли о работе, которые можно
# вспомнить к обеду.
MOTTOS = [
    "Дело двигается не вдохновением, а расписанием.",
    "Сегодня хватит одного шага — но сделанного.",
    "Занятость и работа — разные вещи. Выберите вторую.",
    "Не всё, что срочно, важно. Проверьте список.",
    "Сложное дело начинается с того, что вы открыли файл.",
    "Кто спрашивает, выглядит глупо минуту. Кто не спросил — дольше.",
    "У хорошего решения обычно скучный вид.",
    "Считайте не часы за столом, а сделанное.",
    "Ошибку дешевле признать сегодня, чем защищать месяц.",
    "Договорённость без даты — это пожелание.",
    "Если дело откладывается третий раз, оно либо чужое, либо ненужное.",
    "Прежде чем ускоряться, проверьте направление.",
    "Сделанное на восемьдесят процентов лучше задуманного на сто.",
    "Один разговор экономит неделю переписки.",
    "Планы не сбываются целиком — и всё-таки без них хуже.",
    "Умение остановиться стоит дороже умения терпеть.",
    "Никто не знает, что вы делаете, пока вы не скажете.",
    "Цена «потом» выясняется позже и всегда выше.",
    "Мелочь, которая раздражает каждый день, чинится один раз.",
    "Утро — единственное время, которое ещё никем не занято.",
    "Начатое вчера сегодня уже опыт.",
    "Лучше неудобная правда в отчёте, чем красивая цифра.",
]

# На выходных тон другой: человек не на работе, и подгонять его незачем.
MOTTOS_WEEKEND = [
    "Отдых — часть работы, а не награда за неё.",
    "Дела подождут ровно столько, сколько вы решите.",
    "Выходной, проведённый в телефоне, выходным не считается.",
    "Лучшие мысли приходят, когда их не требуют.",
    "Сегодня можно ничего не успеть. Это тоже план.",
    "Люди помнят, как вы себя вели, а не как вы были заняты.",
    "Отложенный разговор с близкими дороже отложенной задачи.",
    "Хорошая идея переживёт два выходных. Проверено.",
    "Тишина в чате в субботу — признак порядка, а не забвения.",
]

MOTTO_KEY = "digest_motto"       # «нет» — выключить фразу


def _motto(now) -> str:
    """Фраза на сегодня. Одна и та же весь день, разная в соседние дни."""
    bank = MOTTOS_WEEKEND if now.weekday() >= 5 else MOTTOS
    return bank[now.toordinal() % len(bank)]


# Профильные каналы. «Акцент» показывает подборку, а весь материал лежит
# в своём справочнике — и ссылка на него идёт кнопкой под каждым постом.
# Адреса хранятся настройками: каналов будет больше, а код от этого
# меняться не должен.
REF_CHANNELS = {
    "travel": ("ref_travel", "🌍 Все места"),
    "recipes": ("ref_recipes", "🍳 Все рецепты"),
    "books": ("ref_books", "📚 Все книги"),
    "genetics": ("ref_genetics", "⚕️ Все статьи"),
}

# Предложение под постом. Раздел уже собрал внимание — глупо не сказать,
# что по этой теме у вас можно заказать. Ведёт глубокой ссылкой сразу на
# нужный экран бота, а не в главное меню.
#
# Не у каждого раздела оно есть, и это правильно: кнопка «купить» под
# постом, где покупать нечего, обесценивает все остальные.
OFFERS = {
    "genetics": ("🧬 Заказать расшифровку", "genetics"),
    "travel": None,
    "recipes": None,
    "books": None,
    "sport": ("🎾 Теннисный магазин", "shop"),
    "tennis": ("🎾 Теннисная подписка", "tennis"),
}
# Имя бота для ссылок t.me/<бот>?start=… Заполняется само при старте
# из ответа Telegram; команда /digest bot нужна только если понадобится
# вести на другого бота.
BOT_KEY = "bot_username"

# Партнёрская ссылка на книгу. Хранится шаблоном с {q} вместо запроса:
# ведёт на поиск по автору и названию, а не на карточку товара. Карточки
# пришлось бы искать для каждой из тридцати книг и переискивать, когда
# магазин их перевыложит; поиск по названию не ломается никогда.
SHOP_KEY = "book_shop_url"
DISCLOSURE_KEY = "book_shop_note"     # пометка о партнёрской ссылке


# Магазин узнаём по адресу: подпись «Купить» ничего не говорит, а имя
# магазина сразу отвечает на вопрос «бумага или файл».
SHOP_LABELS = (
    ("litres", "📱 Литрес"),
    ("chitai-gorod", "📗 Читай-город"),
    ("ozon", "📦 Ozon"),
    ("labirint", "📚 Лабиринт"),
    ("book24", "📚 Book24"),
    ("wildberries", "📦 WB"),
    ("aviasales", "✈️ Билеты"),
    ("ostrovok", "🏨 Отели"),
    ("travelpayouts", "✈️ Поездка"),
    ("tinkoff", "🏦 Открыть счёт"),
    ("tbank", "🏦 Открыть счёт"),
    ("tochka", "🏦 Открыть счёт"),
    ("alfabank", "🏦 Открыть счёт"),
    ("sber", "🏦 Открыть счёт"),
    ("skillbox", "🎓 Курс"),
    ("netology", "🎓 Курс"),
    ("practicum", "🎓 Курс"),
    ("sportmaster", "🎾 Экипировка"),
    ("samokat", "🛒 Продукты"),
    ("lavka", "🛒 Продукты"),
)

# Оффер раздела: своя ссылка у каждого. Раньше шаблон был один и только для
# книг — банк под рецептом выглядел бы дико, а именно так и вышло бы.
SHOP_SECTION_KEY = "shop_url_"

# Пометка о рекламе у каждого магазина своя: рекламодатель и ИНН разные, и
# одна общая строка была бы неверной для обоих. Ключ — по домену ссылки.
SHOP_NOTE_KEY = "shop_note_"


def _shop_label(url: str) -> str:
    host = urlparse(url or "").netloc.lower()
    for key, label in SHOP_LABELS:
        if key in host:
            return label
    return "🛒 Купить"


def _shop_key(url: str) -> str:
    """Короткое имя магазина по адресу — им же названы настройки пометок.

    У ссылки через партнёрскую сеть в адресе стоит сама сеть, а магазин
    спрятан внутри параметра. Если смотреть только на хост, пометка
    рекламодателя не находится и в пост уходит голый токен — без ООО и
    ИНН, то есть маркировка неполная.
    """
    host = urlparse(url or "").netloc.lower()
    for key, _ in SHOP_LABELS:
        if key in host:
            return key

    inside = unquote(url or "").lower()
    for key, _ in SHOP_LABELS:
        if key in inside:
            return key
    return host.removeprefix("www.") or "shop"


async def _ad_mark(url: str) -> str:
    """Пометка о рекламе для одной ссылки.

    Вид принят такой, как её оформляют сами рекламодатели:

        РЕКЛАМА. ООО «ЛитРес». ИНН 7719571260. ERID: 2Vtzqvwp4GN

    Части разделяются точкой, а не запятой, и токен пишется прописными:
    так пометка читается как отдельная строка документа, а не как хвост
    предложения. Рекламодателя и ИНН задаёт владелец через /digest note,
    токен бот достаёт из самой ссылки.
    """
    note = (await database.get_setting(SHOP_NOTE_KEY + _shop_key(url)) or "").strip()
    if not note:
        note = (await database.get_setting(DISCLOSURE_KEY) or "").strip()
    erid = _erid(url)

    if note and erid and "erid" not in note.lower():
        # Точка в конце пометки уже может стоять — второй не нужно.
        return f"{note.rstrip(' .,;')}. ERID: {erid}"
    if note:
        return note
    return f"ERID: {erid}" if erid else ""


def _erid(url: str) -> str:
    """Рекламный идентификатор из партнёрской ссылки.

    Магазин выдаёт ссылку с параметром erid — это токен из реестра
    рекламы. По российскому закону он должен стоять в самом объявлении, а
    не прятаться внутри адреса: увидеть его, не нажав кнопку, читатель не
    может. Поэтому достаём и печатаем.
    """
    if not url:
        return ""
    query = parse_qs(urlparse(url).query)
    value = (query.get("erid") or [""])[0].strip()
    return value[:64]


def _search_query(title: str) -> str:
    """Автор и название как поисковый запрос. Тире убираем: в поиске
    магазина оно только мешает."""
    return quote(title.replace(" — ", " ").replace("—", " ").strip(), safe="")


async def _check_url(url: str):
    """(куда ведёт, почему не вышло). Одно из двух всегда пусто.

    Партнёрская ссылка — цепочка переходов: сеть, редирект, магазин.
    Сломаться может любое звено, и сломанная ссылка ведёт себя тихо:
    кнопка на месте, нажатия идут, заказов нет. Поэтому ходим по ней
    сами и смотрим, где цепочка кончается.

    Возвращаем хост, а не весь адрес: в конце цепочки он длиной в
    экран, а ответ на вопрос «дошло ли до Литреса» — это хост.
    """
    try:
        import httpx
        from urllib.parse import urlparse
        async with httpx.AsyncClient(timeout=15, follow_redirects=True,
                                     headers={"User-Agent": "Mozilla/5.0"}) as c:
            answer = await c.get(url)
        host = urlparse(str(answer.url)).netloc
        # Главный вопрос — куда привела цепочка, а не какой код вернул
        # магазин. Читай-город отвечает роботу 403, и это защита от
        # роботов, а не сломанная ссылка: сказать «не работает» здесь
        # значит отправить человека чинить целое.
        if answer.status_code in (403, 429):
            return host, ""
        if answer.status_code in (404, 410):
            return "", f"страницы нет ({host})"
        if answer.status_code >= 400:
            return "", f"магазин отвечает {answer.status_code} ({host})"
        return host, ""
    except Exception as e:
        return "", f"не открылась: {type(e).__name__}"


async def _shop_templates(section: str):
    """Все офферы раздела: [(подпись, шаблон)].

    Магазинов у раздела может быть несколько — бумага в одном, файл в
    другом, и выбор между ними читателю как раз и нужен. Каждый пишется
    своей строкой, поэтому настройка разбирается построчно; настройка из
    одной строки ведёт себя ровно как раньше.
    """
    raw = await database.get_setting(SHOP_SECTION_KEY + section)
    if not raw and section == "books":
        raw = await database.get_setting(SHOP_KEY)      # прежняя настройка книг
    out = []
    for line in (raw or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if "|" in line:
            label, url = line.split("|", 1)
            out.append((label.strip() or None, url.strip()))
        else:
            out.append((None, line))
    return out


async def _shop_template(section: str):
    """(подпись, шаблон) первого оффера раздела либо (None, None)"""
    found = await _shop_templates(section)
    return found[0] if found else (None, None)


def _shop_url(template: str, title: str, section: str) -> str:
    """{q} — запрос, {sub} — метка раздела для статистики сети"""
    url = template.replace("{q}", _search_query(title)) if "{q}" in template else template
    return url.replace("{sub}", quote(section, safe=""))


async def _buy_row(section: str, title: str):
    """Кнопки покупки: своя ссылка книги и общий шаблон — обе, если есть.

    Раньше своя ссылка вытесняла шаблон. Но это разные магазины и разные
    товары: у одного бумага, у другого файл. Выбор между ними — то, что
    читателю и нужно, а нам два источника вместо одного.
    """
    row = []
    if section == "books":
        # Своих ссылок у книги может быть две — бумага в одном магазине,
        # файл в другом. Обе ведут на саму книгу, а не на поиск.
        for own in await database.get_book_links(title):
            row.append(InlineKeyboardButton(text=_shop_label(own), url=own))

    for label, template in await _shop_templates(section):
        url = _shop_url(template, title, section)
        text = label or _shop_label(url)
        # Дубль одного магазина двумя кнопками читателю не нужен
        if any(text == b.text for b in row):
            continue
        row.append(InlineKeyboardButton(text=text, url=url))

    # Ведём через свой счётчик: сеть покажет заказы когда-нибудь, а клики
    # видны с первого дня. Пометки о рекламе считаются по исходной ссылке,
    # поэтому оборачиваем в самом конце.
    import links
    return [InlineKeyboardButton(text=b.text, url=links.wrap(b.url, section, title))
            for b in row] or None


def _pairs(row):
    """Кнопки по две в ряд: четыре в строке Telegram сжимает до огрызков"""
    if not row:
        return []
    return [row[i:i + 2] for i in range(0, len(row), 2)]


async def _find_row(section: str):
    """«Найти любую книгу» — под книжным постом.

    Подборка мала, а спрашивают и то, чего в ней нет. Кнопка уводит в
    бота, где читатель ищет сам, — и покупает по той же партнёрской
    ссылке, что и из поста.
    """
    if section != "books":
        return None
    username = await database.get_setting(BOT_KEY)
    if not username:
        return None
    return [InlineKeyboardButton(
        text="🔍 Найти любую книгу",
        url=f"https://t.me/{username.lstrip('@')}?start=findbook")]


async def _weather_row():
    """«Какая погода» под утренним выпуском.

    Кнопка-ссылка, а не callback: читатель мог прийти из репоста и о боте
    не знать — по ссылке он попадает туда сразу, вместе с параметром.
    Погоды в самом посте нет и быть не может: она у каждого своя.
    """
    username = await database.get_setting(BOT_KEY)
    if not username:
        return None
    return [InlineKeyboardButton(
        text="🌦 Какая погода?",
        url=f"https://t.me/{username.lstrip('@')}?start=weather")]


async def _marks_row():
    """«Хотите личную подборку?» под утренним выпуском.

    Ленту выбирает редактор — то, что важно вообще. Человек приходит не
    за этим: один ждёт слова BRCA, другой ключевой ставки, третий
    следит за своей страной. Эти строки проходят мимо него через день.

    Кнопка-ссылка, а не callback: читатель мог прийти из репоста и о
    боте не знать — по ссылке он попадает прямо на экран подборки.
    """
    username = await database.get_setting(BOT_KEY)
    if not username:
        return None
    return [InlineKeyboardButton(
        text="⭐ Хотите личную подборку?",
        url=f"https://t.me/{username.lstrip('@')}?start=metki")]


async def _offer_row(section: str):
    offer = OFFERS.get(section)
    username = await database.get_setting(BOT_KEY)
    if not offer or not username:
        return None
    label, payload = offer
    return [InlineKeyboardButton(
        text=label, url=f"https://t.me/{username.lstrip('@')}?start={payload}")]


TZ_KEY = "digest_tz"             # смещение от UTC в часах
TZ_DEFAULT = 3                   # Москва
# Новости лежат под кодами стран — ru, il, fr, us, — как их сохраняет
# сборщик лент. Слово «Россия» ключом не является, и поиск по нему не
# находил ничего: слот молчал каждое утро.
NEWS_COUNTRY_KEY = "digest_news_country"
NEWS_COUNTRY_DEFAULT = "ru"
NEWS_COUNTRIES = {
    "ru": "🇷🇺 Россия", "il": "🇮🇱 Израиль",
    "fr": "🇫🇷 Франция", "us": "🇺🇸 США",
}
NEWS_ALIASES = {
    "россия": "ru", "russia": "ru", "ru": "ru",
    "израиль": "il", "israel": "il", "il": "il",
    "франция": "fr", "france": "fr", "fr": "fr",
    "сша": "us", "usa": "us", "us": "us",
}

TARGET_KEY = "digest_chat"       # id канала
THREAD_KEY = "digest_thread"     # тема, если целью выбрана группа с разделами

# Дубль в группу. Нужен потому, что Telegram не даёт привязать группу с темами
# как обсуждение канала, а ломать её разделы ради привязки — плохой размен.
# Пока настройка пуста, дубль не идёт и поведение прежнее.
MIRROR_KEY = "digest_mirror"
MIRROR_THREAD_KEY = "digest_mirror_thread"

# Тема задаётся отдельно для каждого раздела: в группе с разделами рецепт
# в теме про генетику выглядит ошибкой, а не публикацией. Раздел без своей
# темы падает на общую, а нет и её — уходит в общий поток группы.
SECTION_ALIASES = {
    "генетика": "genetics", "genetics": "genetics",
    "рецепты": "recipes", "кулинария": "recipes", "recipes": "recipes",
    "путешествия": "travel", "вокруг света": "travel", "travel": "travel",
    "картины": "art", "живопись": "art", "art": "art",
}

# Время последней публикации. Расписание держится не на нём — слот
# помечается датой, — но отметка полезна: по ней видно, когда канал
# в последний раз что-то сказал.
LAST_AT_KEY = "digest_last_at"

MAX_CAPTION = 1024
MAX_MESSAGE = 4096
MAX_FAILS = 3        # столько раз пробуем материал, прежде чем пропустить

# Порядок обхода. Меняется здесь же — раздел добавляется одной строкой,
# если он есть в database.DIGEST_SOURCES.
ROTATION = ["genetics", "recipes", "travel"]

SECTION_TITLES = {
    "genetics": "⚕️ Новости медицины",
    "recipes": "🍳 Кулинария",
    "travel": "🌍 Путешествия",
    "books": "📚 Деловая литература",
    "art": "🖼 Картины",
}

# Названия слотов сетки — для списков, где раньше светились служебные слова
SLOT_TITLES = {
    "morning": "☀️ Утро: новости и курсы",
    "results": "🎾 Итоги матчей",
    "politics": "🏛 Политика за сутки",
    "tennis": "🎾 Расписание тенниса",
    "books": "📚 Деловая литература",
    # Медицинских рубрик в сетке две, и путать их дорого: в 09:30
    # выходит разбор из справочника — ваши статьи, а не лента. Обзор
    # новостей идёт утром, отдельным постом следом за выпуском.
    "genetics": "⚕️ Новости медицины: заголовки дня",
    "puzzle": "🧩 Задача дня",
    "travel": "🌍 Путешествия",
    "art": "🖼 Картина дня",
    "sport": "🏆 Спортивный факт",
    "dinner": "🍳 Рецепт на ужин",
}

# Вопрос читателю под каждым постом. Формулировка своя для раздела: «были
# там?» под рецептом бессмысленно. Это не украшение — вещание превращается
# в разговор, и по счётчику видно, что вообще читают.
# Рамка повтора. Материал, вышедший месяц назад, публикуется не как
# новость, а как приглашение: «приготовим лазанью? напоминаю рецепт».
# Тот же текст в другой рамке — это другой пост, а не задвоение.
# Название стоит первым и в именительном падеже. «Приготовим лазанья
# болоньезе?» — то, что выходит при подстановке в середину фразы: склонять
# русские названия автоматически нельзя, а так грамматика верна всегда.
REPEAT_LEAD = {
    "books": "📚 {title} — перечитать?\n\nНапоминаю, о чём она.",
    "recipes": "🍳 {title} — приготовим?\n\nНапоминаю рецепт.",
    "travel": "🌍 {title} — помните это место?\n\nНапоминаю, чем оно хорошо.",
    "genetics": "⚕️ {title} — напоминаю коротко.",
}
REPEAT_MIN_DAYS = 30      # раньше повтор читается как сбой, а не как «а помните»

# Отклик от первого лица, а не от второго: «Готовили» — вопрос бота
# читателю, «Я приготовил» — его собственная отметка. Нажатие на вторую
# ощущается как своё действие, а не как ответ на опрос.
VOTE_LABELS = {
    "genetics": "💡 Знали это",
    "recipes": "🍳 Я приготовил",
    "travel": "📍 Я здесь был",
    # «Читали?» — вопрос о прошлом, «Рекомендую» — поступок читателя,
    # и он же полезнее: советы видно, а прочитанное ни на что не влияет.
    "books": "👍 Рекомендую",
}


async def _chat_name(bot: Bot, chat_id) -> str:
    """Название чата по номеру. Номер владельцу ни о чём не говорит —
    найти по нему группу в Telegram нельзя, а бот её знает."""
    try:
        chat = await bot.get_chat(int(chat_id))
    except Exception:
        return ""
    name = chat.title or chat.full_name or ""
    if chat.username:
        name += f" · @{chat.username}"
    elif getattr(chat, "invite_link", None):
        name += f" · {chat.invite_link}"
    return name


async def _target():
    """(чат, тема) либо (None, None), если канал ещё не задан"""
    chat = await database.get_setting(TARGET_KEY)
    if not chat:
        return None, None
    thread = await database.get_setting(THREAD_KEY)
    try:
        return int(chat), int(thread) if thread else None
    except (TypeError, ValueError):
        return None, None


async def _build(section: str, item_id: int):
    """(заголовок, текст, фото, видео, ссылка) материала конкретного раздела"""
    if section == "genetics":
        row = await database.get_article(item_id)
        if not row:
            return None
        title, text, photo, video, link = row
        return title, text, photo, video, link

    if section == "recipes":
        row = await database.get_recipe_by_id(item_id)
        if not row:
            return None
        text, video, link, photo = row
        title = (text or "").strip().split("\n")[0][:80]
        return title, text, photo, video, link

    if section == "books":
        row = await database.get_book_by_id(item_id)
        if not row:
            return None
        text, cover = row
        title = (text or "").strip().split("\n")[0][:80]
        return title, text, cover, None, None

    if section == "travel":
        row = await database.get_travel_place(item_id)
        if not row:
            return None
        country, place, text, photo, video, link = row
        return f"{place} · {flags.with_flag(country)}", text, photo, video, link

    return None


def _where_line(section: str, title: str, repeat: bool) -> str:
    """«Живерни · 🇫🇷 Франция» — строка под заголовком раздела.

    У путешествий место и страна лежат отдельными полями базы
    (travel_places.place и country_ru), а в описание попадают не всегда:
    автор пишет, чем место хорошо, а не где оно находится. Заголовок же
    в посте общий, «🌍 Путешествия», — и читатель видел рассказ, из
    которого нельзя узнать ни города, ни страны.

    Собранный заголовок при этом существовал: _build склеивает его из
    обоих полей. Но в сам пост он шёл только при повторе («помните это
    место?»), а при первой публикации пропадал целиком.

    У книг и рецептов так не выходит: там заголовок и есть первая
    строка самого текста, и выносить её наверх значило бы задвоить.

    При повторе строки нет: место уже названо в заголовке-вопросе, а
    заголовок повтора состоит из двух абзацев («помните это место? /
    Напоминаю, чем оно хорошо»), и страна, приклеенная следом, повисает
    отдельной строкой посреди вводной фразы.
    """
    if section != "travel" or repeat or not title:
        return ""
    return title


def _fit(text: str, tail: str, has_media: bool) -> str:
    """Собрать пост так, чтобы хвост с пометками уцелел целиком.

    Хвост — это маркировка рекламы и прощание; он короткий и обязан
    остаться при объявлении. Длинным бывает описание, его и укорачиваем.
    """
    limit = MAX_CAPTION if has_media else MAX_MESSAGE
    if len(text) + len(tail) <= limit:
        return text + tail

    room = limit - len(tail) - 1
    if room < 200:          # пометки сами длиннее поста — резать нечего
        return (text + tail)[:limit]
    cut = text[:room]
    edge = max(cut.rfind("\n"), cut.rfind(" "))
    if edge > room // 2:
        cut = cut[:edge]
    return cut.rstrip() + "…" + tail


def _split_caption(caption: str) -> tuple[str, str]:
    """Подпись под медиа и остаток. Режем по последнему переводу строки или
    пробелу, чтобы слово не разрывалось посередине."""
    if len(caption) <= MAX_CAPTION:
        return caption, ""
    # Сначала — по абзацам: продолжение с нового абзаца читается как
    # продолжение, а с середины фразы — как обрыв.
    blocks = caption.split("\n\n")
    taken = []
    for block in blocks:
        if len("\n\n".join(taken + [block])) > MAX_CAPTION:
            break
        taken.append(block)
    if taken and len(taken) < len(blocks) and len("\n\n".join(taken)) > MAX_CAPTION // 3:
        return "\n\n".join(taken).rstrip(), "\n\n".join(blocks[len(taken):]).strip()
    head = caption[:MAX_CAPTION]
    cut = max(head.rfind("\n"), head.rfind(" "))
    if cut < MAX_CAPTION // 2:      # сплошной текст без пробелов — режем как есть
        cut = MAX_CAPTION
    return caption[:cut].rstrip(), caption[cut:].strip()


MD_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")


def _visible_len(text: str) -> int:
    """Сколько знаков из размеченного текста увидит читатель.

    Телеграм меряет подпись ПОСЛЕ разбора разметки: адрес ссылки
    уезжает в entity и в тысячу знаков не входит вовсе, звёздочки
    курсива исчезают, обратная косая перед экранированным знаком —
    тоже.

    Мерили сырой markdown — и утренний выпуск с четырьмя ссылками
    «не помещался» в подпись, хотя читателю его видно знаков на
    девятьсот. Четыре адреса весили больше трёхсот знаков, пост
    разваливался надвое на ровном месте, и «Подробности» уезжали
    отдельным сообщением без начала.
    """
    plain = MD_LINK.sub(lambda m: m.group(1), text)
    count, i = 0, 0
    while i < len(plain):
        char = plain[i]
        if char == "\\" and i + 1 < len(plain):
            count += 1
            i += 2
            continue
        if char in "*_`":
            i += 1
            continue
        count += 1
        i += 1
    return count


def _split_by_paragraph(caption: str) -> tuple[str, str]:
    """То же, но по границе абзаца.

    Утренний выпуск размечен Markdown'ом, и разрыв посреди абзаца
    оставляет незакрытую звёздочку или скобку ссылки. Telegram на это
    отвечает отказом всему сообщению — то есть пропавшим утром, а не
    кривой строкой. По пустой строке так не выходит: разметка каждого
    абзаца закрыта внутри него.
    """
    if _visible_len(caption) <= MAX_CAPTION:
        return caption, ""

    blocks = caption.split("\n\n")
    head, used = [], 0
    for block in blocks:
        size = _visible_len(block) + (2 if head else 0)
        if head and used + size > MAX_CAPTION:
            break
        head.append(block)
        used += size
    # Первый же абзац длиннее подписи — по абзацам не разложить.
    if len(head) == len(blocks) or _visible_len(head[0]) > MAX_CAPTION:
        return _split_caption(caption)
    return ("\n\n".join(head).rstrip(),
            "\n\n".join(blocks[len(head):]).strip())


async def _send(bot: Bot, chat: int, thread, caption: str, photo, video, markup):
    """Отправляет пост и возвращает сообщение, к которому привязана публикация.

    При отказе повторяет один раз без кнопок: битая ссылка в кнопке — самая
    частая причина отказа, и пост без кнопки несравнимо лучше, чем материал,
    который третий день не может выйти.

    Повтор — только для той части, которая не прошла: общий повтор всего
    поста отправил бы картинку во второй раз.
    """
    async def once(send, kb, **kwargs):
        try:
            return await send(reply_markup=kb, **kwargs)
        except Exception as e:
            if not kb:
                raise
            logging.warning(f"Дайджест: отказ с кнопками ({e}) — повторяю без них")
            return await send(reply_markup=None, **kwargs)

    if photo or video:
        media = bot.send_video if video else bot.send_photo
        head, tail = _split_caption(caption)
        # Подпись под картинкой несёт настоящий текст, а не одно название
        # раздела: если продолжение не уйдёт, пост всё равно осмысленный.
        sent = await once(
            lambda **kw: media(chat, video or photo, caption=head, parse_mode=None,
                               message_thread_id=thread, **kw),
            None if tail else markup)
        if tail:
            await once(
                lambda **kw: bot.send_message(chat, tail[:MAX_MESSAGE], parse_mode=None,
                                              message_thread_id=thread, **kw),
                markup)
        return sent

    return await once(
        lambda **kw: bot.send_message(chat, caption[:MAX_MESSAGE], parse_mode=None,
                                      message_thread_id=thread, **kw),
        markup)


async def _mirror_thread(section: str) -> str:
    """Тема для раздела: своя, иначе общая, иначе общий поток группы"""
    return (await database.get_setting(f"{MIRROR_THREAD_KEY}_{section}")
            or await database.get_setting(MIRROR_THREAD_KEY))


# Подписи ветки клуба по разделам: приглашение должно называть то, что
# человек там найдёт, а не «наша группа».
CLUB_LABELS = {
    "books": "💬 Обсудить книги в клубе",
    "genetics": "💬 Спросить про анализы",
    "travel": "💬 Спросить про поездку",
    "dinner": "💬 Кухня клуба",
    "recipes": "💬 Кухня клуба",
    "tennis": "💬 Теннис в клубе",
    "sport": "💬 Спорт в клубе",
    "morning": "💬 Обсудить в клубе",
    "puzzle": "💬 Разобрать задачу",
    # У картины вопрос к людям другой, чем к новости: не «что думаете»,
    # а «куда бы повесили». На него отвечают охотнее.
    "art": "💬 Поговорить о работе",
}
CLUB_DEFAULT = "💬 Обсудить в клубе"
CLUB_LINK_KEY = "digest_club_link"   # публичная ссылка-приглашение, если есть


async def _club_username(chat_id: int, bot: Bot = None):
    """Юзернейм группы, если она публичная. Спрашиваем у Telegram один раз.

    Кэш читаем всегда, даже когда бота под рукой нет: иначе уже известное
    имя терялось и ссылка снова получалась «для своих».
    """
    cached = await database.get_setting("digest_club_username")
    if cached:
        return None if cached == "-" else cached
    if bot is None:
        return None
    try:
        chat = await bot.get_chat(chat_id)
    except Exception as e:
        logging.warning(f"Группа не опрошена: {e}")
        return None
    await database.set_setting("digest_club_username", chat.username or "-")
    return chat.username


async def _club_row(section: str, bot: Bot = None):
    """Кнопка в тему группы, где этот раздел обсуждают.

    Адрес собираем из настроек дубля: бот уже знает и чат, и тему каждого
    раздела, вписывать их отдельно незачем.

    Форма ссылки решает всё. У публичной группы это t.me/<имя>/<тема> —
    она открывается у любого, даже не вступившего, и ведёт сразу в нужную
    ветку. У закрытой остаётся t.me/c/<чат>/<тема>, а она работает только
    у участников, поэтому для закрытой лучше задать приглашение.
    """
    label = CLUB_LABELS.get(section, CLUB_DEFAULT)

    # Заданная вручную ссылка на клуб перевешивает и работает сама по себе:
    # раньше кнопки не было вовсе, пока не настроен дубль постов, — а это
    # разные вещи, обсуждение может жить и без дубля.
    invite = await database.get_setting(CLUB_LINK_KEY)
    if invite:
        return [InlineKeyboardButton(text=label, url=invite)]

    target = await database.get_setting(MIRROR_KEY)
    if not target:
        return None
    thread = await _mirror_thread(section)
    try:
        chat_id = int(target)
    except (TypeError, ValueError):
        return None

    username = await _club_username(chat_id, bot)
    if username:
        url = f"https://t.me/{username}/{thread}" if thread else f"https://t.me/{username}"
    else:
        internal = str(chat_id).removeprefix("-100")
        url = (f"https://t.me/c/{internal}/{thread}" if thread
               else f"https://t.me/c/{internal}")
    return [InlineKeyboardButton(text=label, url=url)]


async def _channel_username(bot: Bot, chat_id: int):
    """Юзернейм канала — из него собирается ссылка на конкретный пост"""
    cached = await database.get_setting("digest_channel_username")
    if cached:
        return None if cached == "-" else cached
    try:
        chat = await bot.get_chat(chat_id)
    except Exception as e:
        logging.warning(f"Канал не опрошен: {e}")
        return None
    await database.set_setting("digest_channel_username", chat.username or "-")
    return chat.username


def _section_title(section: str) -> str:
    """Название раздела по-русски.

    Разделы справочников и слоты сетки лежат в разных словарях, а «politics»
    есть только во втором. Из-за этого в предупреждении о сломанном дубле
    светилось служебное слово — имя переменной вместо названия поста.
    """
    return (SECTION_TITLES.get(section)
            or SLOT_TITLES.get(section)
            or section)


def _mirror_reason(error: str, thread: str) -> str:
    """Почему дубль не прошёл и что с этим делать — словами.

    Telegram отвечает кодом вроде TOPIC_CLOSED, и это всё, что было в
    предупреждении. Код не говорит, ни что закрыто, ни где это открывают,
    а совет под ним стоял один на все случаи: «задайте тему». При закрытом
    общем потоке он ещё и неверный — тему не задать, её сначала надо
    создать.
    """
    low = error.lower()
    up = error.upper()

    if "TOPIC_CLOSED" in up:
        if thread:
            return ("Тема в группе закрыта — в закрытую Telegram не даёт "
                    "писать даже администратору.\n\n"
                    "Откройте её (в теме → ⋯ → «Открыть тему») или выберите "
                    "другую: напишите <code>/id</code> в ней.")
        return ("Тема не задана, поэтому дубль уходит в общий поток группы — "
                "а он закрыт.\n\n"
                "Кнопка ниже заведёт тему сама и дошлёт в неё этот пост. "
                "Или откройте общий поток, или напишите <code>/id</code> в "
                "любой теме группы.")
    if "TOPIC_DELETED" in up:
        return ("Темы больше нет — её удалили. Напишите <code>/id</code> в "
                "той, что осталась, или заведите новую кнопкой ниже.")
    if "THREAD_NOT_FOUND" in up or "thread not found" in low:
        return ("Такой темы в группе нет: номер устарел. Напишите "
                "<code>/id</code> в нужной теме.")
    if "CHAT_WRITE_FORBIDDEN" in up or "not enough rights" in low:
        return ("У бота нет права писать в группу. Сделайте его там "
                "администратором — или хотя бы разрешите отправку "
                "сообщений.")
    if "CHAT_ADMIN_REQUIRED" in up or "not a member" in low:
        return ("Бота нет в группе или его права сняли. Добавьте его и "
                "сделайте администратором.")
    if "chat not found" in low:
        return ("Группа не найдена: номер неверный или бота из неё убрали. "
                "Напишите <code>/id</code> в группе заново.")
    if "USER_IS_BLOCKED" in up or "blocked" in low:
        return "Бота заблокировали в группе."
    return ("Если тема не задана, задайте её: напишите <code>/id</code> в "
            "нужной теме группы.")


# Имя темы, которую бот заводит сам. Общее, а не по разделу: тема нужна
# одна, чтобы канал не расползался по группе десятком веток.
FORUM_TOPIC_NAME = "📣 Акцент"


async def _mirror(bot: Bot, from_chat: int, message_id: int, section: str,
                  markup: InlineKeyboardMarkup = None, complain: bool = True):
    """Дублирует свежий пост в группу, если она задана.

    Отвечает причиной: "" — дошло, иначе ответ Telegram. Нужно для
    ручной досылки: о повторной поломке предупреждение молчит (оно
    приходит раз на ошибку), и человек у кнопки остался бы без ответа.

    Раньше дубль был пересылкой — ради подписи канала, по которой
    участники группы в него переходят. Но пересылка не переносит кнопки:
    они принадлежат исходному сообщению. В группе оставались текст и
    обложка без «Купить», без справочника и без заказа.

    Поэтому копия плюс явная кнопка «Читать в канале». Переход она даёт
    не хуже подписи, а всё остальное доезжает целиком.

    Ошибка дубля не отменяет публикацию: пост в канале уже вышел, и
    сбрасывать его из-за недоступной группы было бы хуже.
    """
    target = await database.get_setting(MIRROR_KEY)
    if not target:
        return "группа для дубля не задана"
    thread = await _mirror_thread(section)

    # Кнопку клуба в самой группе не показываем: она ведёт туда же, где
    # человек уже находится.
    club = await _club_row(section, bot)
    club_url = club[0].url if club else None
    rows = [row for row in (markup.inline_keyboard if markup else [])
            if not (club_url and len(row) == 1 and row[0].url == club_url)]

    username = await _channel_username(bot, from_chat)
    source = (f"https://t.me/{username}/{message_id}" if username
              else f"https://t.me/c/{str(from_chat).removeprefix('-100')}/{message_id}")
    rows.append([InlineKeyboardButton(text="📣 Читать в «Акценте»", url=source)])

    try:
        await bot.copy_message(
            chat_id=int(target), from_chat_id=from_chat, message_id=message_id,
            message_thread_id=int(thread) if thread else None,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
    except Exception as e:
        logging.error(f"Дайджест: пост вышел, но дубль в группу не прошёл: {e}")
        # Пост в канале есть, в группе его нет, и заметить это можно,
        # только зайдя в группу и вспомнив, что там чего-то не хватает.
        # Поэтому говорим прямо — но не чаще раза на раздел, иначе
        # сломанная тема будет писать по сообщению на каждую публикацию.
        try:
            mark = f"mirror_fail_{section}"
            if complain and await database.get_setting(mark) != str(e)[:60]:
                await database.set_setting(mark, str(e)[:60])

                # Кнопки несут номер поста: иначе дослать его можно только
                # командой, а для неё надо идти в канал за номером из ссылки.
                rows = []
                if not thread:
                    rows.append([InlineKeyboardButton(
                        text="📂 Завести тему и дослать",
                        callback_data=f"mirrornew_{section}_{message_id}")])
                rows.append([InlineKeyboardButton(
                    text="📤 Дослать ещё раз",
                    callback_data=f"mirroragain_{section}_{message_id}")])

                await bot.send_message(
                    config.ADMIN_ID,
                    f"⚠️ <b>Дубль не дошёл до группы</b>\n\n"
                    f"{html.escape(_section_title(section))}, "
                    f"{'тема ' + html.escape(str(thread)) if thread else 'общий поток'}\n\n"
                    f"{_mirror_reason(str(e), thread)}\n\n"
                    f"<i>В канале пост вышел — не дошла только копия.</i>\n"
                    f"<code>{html.escape(str(e)[:200])}</code>",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
        except Exception:
            pass
        return str(e)
    else:
        # Получилось — забываем прошлую жалобу, чтобы следующая поломка
        # не показалась повтором и не промолчала.
        try:
            await database.set_setting(f"mirror_fail_{section}", "")
        except Exception:
            pass
        return ""


async def _ad_block() -> str:
    """Рекламная вставка, если она задана и срок не вышел"""
    text = await database.get_setting("digest_ad")
    if not text:
        return ""
    until = await database.get_setting("digest_ad_until")
    if until:
        try:
            if datetime.fromisoformat(until) < datetime.now():
                return ""
        except ValueError:
            pass
    return f"\n\n———\n{text}"


async def publish_next(bot: Bot, only: str = None, lead: str = None,
                       farewell: str = None) -> str:
    """Публикует материал. С only — строго из этого раздела, по сетке;
    без него — по кругу, как было до появления расписания."""
    chat, thread = await _target()
    if not chat:
        return "канал не задан — публикация пропущена"

    if only:
        order = [only]
    else:
        # Идём по кругу, начиная с раздела, следующего за прошлым: так разделы
        # чередуются, а исчерпанные не блокируют остальные.
        last = await database.get_setting("digest_last_section")
        order = ROTATION[ROTATION.index(last) + 1:] + ROTATION[:ROTATION.index(last) + 1] \
            if last in ROTATION else ROTATION

    # Почему материал не прошёл — по разделам. «Публиковать нечего» при
    # двадцати пяти ждущих записях звучит как «их нет», и владелица идёт
    # искать поломку там, где её не было: материал есть, он просто весь
    # отбракован, и причина у брака одна на всех.
    rejected = {}

    for section in order:
        # Идём по кандидатам, пока не найдётся годный к публикации.
        # Непрошедшие остаются в очереди и ждут вас в буфере.
        item_id, built, repeat = None, None, False
        for candidate in await database.next_candidates(section):
            made = await _build(section, candidate)
            if not made:
                await database.mark_published(section, candidate)  # битую запись пропускаем
                continue
            why = readiness(section, made)
            if why:
                # Материал остаётся в очереди, но теперь не молча: если
                # дело только в картинке, владелица получает задание с
                # кнопкой. Иначе он ждал бы месяцами, а узнать о нём
                # можно было, лишь открыв «Что править».
                if why == "нет фотографии":
                    try:
                        import content_plan
                        await content_plan.ask_photo(bot, section, candidate,
                                                     made[0])
                    except Exception as e:
                        logging.warning(f"Задание на фото не ушло: {e}")
                rejected[why] = rejected.get(why, 0) + 1
                continue
            item_id, built, repeat = candidate, made, False
            break

        # Нового годного нет — берём давнее напоминанием
        if not item_id:
            candidate = await database.oldest_published(section, REPEAT_MIN_DAYS)
            made = await _build(section, candidate) if candidate else None
            if made and not readiness(section, made):
                item_id, built, repeat = candidate, made, True

        if not item_id:
            continue

        title, text, photo, video, link = built
        head = SECTION_TITLES.get(section, section)
        if repeat:
            # Название в вопросе обязательно: «приготовим лазанью?» зовёт,
            # а безымянное «приготовим?» не значит ничего.
            # Для путешествий заголовок собран как «Живерни · 🇫🇷 Франция»;
            # в вопрос идёт только само место.
            short = title.split(" · ")[0].strip()
            head = REPEAT_LEAD.get(section, head).format(title=short)
        if lead:
            head = lead
        # Где это находится — строкой под заголовком. Иначе у путешествий
        # место и страна не попадают в пост вовсе: они лежат отдельными
        # полями базы, а заголовок раздела общий.
        where = _where_line(section, title, repeat)
        if where:
            head = f"{head}\n{where}"
        # Кнопку покупки считаем здесь, до текста: пометка о партнёрской
        # ссылке идёт в сам пост, а не под ним, и знать о кнопке надо раньше.
        buy = await _buy_row(section, title)

        body = (text or title or "").strip()

        tail = ""
        if buy:
            # Своя строка на каждый магазин: у Литреса свой ИНН и erid, у
            # Читай-города свой, и валить их в одну пометку нельзя.
            import links
            marks = [m for m in [await _ad_mark(links.unwrap(b.url)) for b in buy] if m]
            if marks:
                tail += "\n\n" + "\n".join(dict.fromkeys(marks))
        if farewell:
            tail += f"\n\n{farewell}"
        tail += await _ad_block()

        # Пометка о рекламе обязана стоять в самом объявлении. Четыре
        # магазина дают четыре строки, и длинное описание выталкивало их
        # во второе сообщение — то есть реклама оставалась без маркировки.
        # Поэтому режем описание, а не пометку.
        split = section in SPLIT_OK and not buy
        caption = _fit(f"{head}\n\n{body}", tail, bool(photo or video) and not split)

        rows = []
        # Ссылку чиним перед тем, как ставить в кнопку: материалы, ввезённые
        # до починки смещений, хранят обрубки вида «ttps://…», а такую кнопку
        # Telegram отвергает вместе со всем сообщением.
        import genetics
        safe_link = genetics.normalize_link(link)
        if safe_link:
            rows.append([InlineKeyboardButton(text="🔗 Подробнее", url=safe_link)])
        # Где это на карте — сразу под ссылкой: это первое, что ищут после
        # «хочу туда». Рядом — своя карта читателя (travel_map.py).
        if section == "travel":
            try:
                import travel_map
                geo = await database.get_travel_place(item_id)
                if geo:
                    rows.append(await travel_map.post_row(item_id, geo[0], geo[1]))
            except Exception as e:
                logging.warning(f"Дайджест: кнопка карты не встала: {e}")
        # Делимся каналом, а не отдельным постом: ссылка на пост приводит
        # читателя к одной записи, ссылка на канал — к подписке.
        # Ссылка на профильный справочник: пост — подборка, а всё остальное
        # лежит там, и путь туда должен быть в один щелчок.
        ref = REF_CHANNELS.get(section)
        if ref:
            url = await database.get_setting(ref[0])
            if url:
                rows.append([InlineKeyboardButton(text=ref[1], url=url)])

        if buy:
            rows.extend(_pairs(buy))

        finder = await _find_row(section)
        if finder:
            rows.append(finder)

        club = await _club_row(section, bot)
        if club:
            rows.append(club)

        # Язык и звонок идут после клуба: обсуждение — про этот пост, а
        # эти две — про то, что человек делает завтра. Язык первым:
        # выучить можно заранее, а звонить приходится уже на месте.
        speak = await _lang_row(section, title)
        if speak:
            rows.append(speak)

        call = await _call_row(section)
        if call:
            rows.append(call)

        offer = await _offer_row(section)
        if offer:
            rows.append(offer)

        # Отклик читателя. Счётчик показывается прямо на кнопке — пустая
        # кнопка «нравится» не говорит ничего, а «Были здесь · 14» говорит.
        label = VOTE_LABELS.get(section)
        if label:
            rows.append([InlineKeyboardButton(
                text=label, callback_data=f"vote_{section}_{item_id}")])

        channel_url = await database.get_setting("channel_url")
        if channel_url:
            rows.append([InlineKeyboardButton(
                text="📤 Поделиться",
                url="https://t.me/share/url?url=" + quote(channel_url, safe=""))])
        markup = InlineKeyboardMarkup(inline_keyboard=rows) if rows else None

        try:
            # parse_mode=None: текст пришёл из чужого поста и разметкой не является
            sent = await _send(bot, chat, thread, caption, photo, video, markup)
        except (TelegramForbiddenError, TelegramNetworkError, TelegramRetryAfter) as e:
            # Канал недоступен целиком — материал ни при чём. Очередь стоит
            # на месте: иначе за время недоступности весь архив пометился бы
            # вышедшим, ни разу не выйдя.
            await database.set_setting(
                "digest_last_error", f"канал недоступен: {str(e)[:180]}")
            logging.error(f"Дайджест: канал недоступен — {e}")
            return f"канал недоступен: {e}"
        except Exception as e:
            # Отказ по самому материалу. Три попытки — и пропускаем: один
            # непубликуемый материал три дня подряд не давал каналу ни одной
            # новой записи, и это хуже, чем потерять одну запись.
            key = f"digest_fail_{section}_{item_id}"
            fails = int(await database.get_setting(key) or 0) + 1
            await database.set_setting(key, str(fails))
            await database.set_setting(
                "digest_last_error", f"{section}/{item_id} ({fails}): {str(e)[:180]}")
            logging.error(f"Дайджест: {section}/{item_id} не вышел ({fails}/{MAX_FAILS}) — {e}")
            if fails >= MAX_FAILS:
                await database.mark_published(section, item_id)
                await database.set_setting(LAST_AT_KEY, datetime.now().isoformat())
                return f"материал пропущен после {fails} попыток: {e}"
            return f"ошибка публикации, попытка {fails} из {MAX_FAILS}: {e}"

        if repeat:
            await database.mark_repeated(section, item_id, sent.message_id)
        else:
            await database.mark_published(section, item_id, sent.message_id)
        await database.set_setting("digest_last_section", section)
        await database.set_setting(LAST_AT_KEY, datetime.now().isoformat())
        await _mirror(bot, chat, sent.message_id, section, markup)
        kind = "напоминание" if repeat else "опубликовано"
        return f"{kind}: {section}/{item_id} — {title[:50]}"

    if rejected:
        what = ", ".join(f"{n} — {why}" for why, n in
                         sorted(rejected.items(), key=lambda x: -x[1]))
        return (f"публиковать нечего: все готовые отбракованы ({what}). "
                f"Чинить — в «Что править»")
    return "публиковать нечего: новых нет, а повторы ещё не отлежались"


# =====================================================================
# СЛОТЫ ДНЯ
# =====================================================================

async def _local_now():
    """Время у читателя, а не на сервере: Render живёт по UTC, а канал —
    по часам своей аудитории."""
    try:
        offset = int(await database.get_setting(TZ_KEY) or TZ_DEFAULT)
    except (TypeError, ValueError):
        offset = TZ_DEFAULT
    return datetime.now(timezone.utc) + timedelta(hours=offset)


# =====================================================================
# ПАУЗА РАЗДЕЛА
# =====================================================================
#
# Когда в канале идёт большое событие — турнир на три дня, — остальная
# сетка ему мешает. Генетика и путешествия между репортажами с корта не
# читаются: они не плохие, они не про то, зачем человек сейчас открыл
# канал.
#
# Выключать правкой SCHEDULE нельзя. Закомментированный раздел не
# возвращается сам, и через месяц никто не вспомнит, почему его нет, —
# так разделы и пропадают навсегда. Пауза живёт в настройке, видна в
# /digest и снимается той же кнопкой, которой поставлена.
#
# Пауза — про сетку, а не про запрет. Кнопка «Опубликовать сейчас»
# выпускает раздел и на паузе: владелица нажала сама, значит хочет.
PAUSE_KEY = "digest_paused"


async def paused_slots() -> set:
    """Разделы, которые сейчас не выходят по расписанию."""
    raw = await database.get_setting(PAUSE_KEY) or ""
    return {s for s in (x.strip() for x in raw.split(",")) if s}


async def set_paused(slots) -> set:
    """Записать список целиком. Неизвестные имена отбрасываем: иначе
    опечатка молча осталась бы в настройке и выглядела как пауза."""
    known = {s for _, s, _ in SCHEDULE}
    keep = sorted(s for s in slots if s in known)
    await database.set_setting(PAUSE_KEY, ",".join(keep))
    return set(keep)


async def toggle_pause(slot: str) -> bool:
    """Переключить паузу раздела. Возвращает True, если теперь молчит."""
    now = await paused_slots()
    off = slot not in now
    now.add(slot) if off else now.discard(slot)
    await set_paused(now)
    return off


async def _due_slot():
    """Слот, которому пора выйти сегодня, либо None.

    Берём самый поздний из наступивших и ещё не вышедших: если сервис спал
    полдня, выходит один свежий пост, а не залп из трёх пропущенных.
    """
    now = await _local_now()
    today = now.strftime("%Y-%m-%d")

    # Порядок берём по времени, а не по тому, как слоты записаны: на
    # выходных сдвинутое утро меняет их местами, и «самый поздний из
    # наступивших» иначе выбирался бы неверно.
    day = sorted(((_slot_at(at, slot, now), slot, greeting)
                  for at, slot, greeting in SCHEDULE), key=lambda x: x[0])

    off = await paused_slots()
    ready = None
    for (hh, mm), slot, greeting in day:
        # Раздел на паузе не просто молчит, а выбывает из перебора: иначе
        # он остался бы «невышедшим» и забирал бы очередь у следующих.
        if slot in off:
            continue
        if (now.hour, now.minute) < (hh, mm):
            continue
        if await database.get_setting(f"digest_slot_{slot}") == today:
            continue
        ready = (slot, greeting)
    return ready


async def _mark_slot(slot: str):
    now = await _local_now()
    await database.set_setting(f"digest_slot_{slot}", now.strftime("%Y-%m-%d"))


QUIET_FROM = 22          # с этого часа ночные события придерживаем


async def night_hold() -> bool:
    """Ночь: громкое событие придержать до утреннего выпуска.

    Теннис идёт по всему миру, и снятие в Австралии приходится на три
    часа ночи по часам канала. Прилетевшее тогда уведомление будит и
    теряется: наутро человек видит его последним непрочитанным где-то
    под вчерашним вечером, а сверху уже лежит сегодняшнее утро.

    Так и вышло со снятием Алекса Молчана: событие упало в 7:34, за
    двадцать с лишним минут до «Доброе утро», — то есть открывало день
    вместо приветствия.

    Поэтому тишина с 22:00 и до выхода утреннего выпуска. Событие при
    этом не теряется: оно не отмечается показанным и уходит в канал
    первым же обходом после утра.
    """
    now = await _local_now()
    if now.hour >= QUIET_FROM:
        return True
    today = now.strftime("%Y-%m-%d")
    return await database.get_setting("digest_slot_morning") != today


async def _news_text(code: str) -> str:
    """Заголовки строкой.

    get_daily_news отдаёт пару «текст и дата», и пара непустая всегда —
    даже когда новостей нет, она равна (None, None). Проверка на пустоту
    поэтому не срабатывала, а strip падал на кортеже: утро молчало каждый
    день, а причина оседала в логе.
    """
    got = await database.get_daily_news(code)
    content = got[0] if isinstance(got, (tuple, list)) else got
    return (content or "").strip()


async def _news_country() -> str:
    raw = (await database.get_setting(NEWS_COUNTRY_KEY) or NEWS_COUNTRY_DEFAULT)
    return NEWS_ALIASES.get(raw.strip().lower(), raw.strip().lower())


# Сводка новостей. По заголовкам никто не переходит — и правильно
# делает: заголовок сам по себе не говорит, что случилось и при чём тут
# читатель. Поэтому выше ссылок идут несколько строк о том, что стоит за
# ними; ссылки остаются ниже для тех, кто захочет подробностей.
SUMMARY_KEY = "digest_news_summary"      # «дата|текст» — чтобы не спрашивать дважды
SUMMARY_MODEL = "claude-haiku-4-5-20251001"
SUMMARY_MAX = 420

SUMMARY_PROMPT = (
    "Ты редактор делового телеграм-канала для предпринимателей, "
    "говорящих по-русски и живущих в разных странах.\n\n"
    "Из заголовков ниже сделай короткую сводку: 3–4 предложения о том, "
    "что произошло и чем это касается человека, у которого своё дело.\n\n"
    "Правила:\n"
    "— пиши только о том, что есть в заголовках, ничего не додумывай;\n"
    "— если заголовки между собой не связаны, назови главное и не "
    "натягивай общую тему;\n"
    "— никаких советов покупать, продавать или вкладывать — это реклама "
    "финансовых услуг, её нельзя;\n"
    "— без вступлений вроде «сегодня в новостях», сразу по делу;\n"
    "— спокойный тон, никаких восклицаний и эмодзи;\n"
    "— обычный текст без разметки."
)


# Вступление модель приписывает даже там, где промпт его прямо запрещает:
# «Вот сводка по заголовкам:», «Краткий обзор:». Просить второй раз
# бесполезно — срезаем сами. Правило узкое нарочно: короткое начало до
# двоеточия, без точки внутри и с одним из служебных слов. «Главное:
# геном прочитан» под него не попадёт и останется как есть.
INTRO_WORDS = ("сводк", "обзор", "вот ", "кратко", "краткий", "итог",
               "summary", "заголовк")


# Промпт просит вернуть пустую строку, когда сказать нечего, — и модель
# эту просьбу иногда понимает буквально наоборот: вместо пустоты пишет
# предложение о том, что информации нет. Так в канале и вышло «В тексте
# нет информации об игроке, который недоиграл матч…» — служебная
# реплика посреди рубрики «Неожиданность».
#
# Чиним кодом, а не ещё одной строчкой в промпте: просьба уже есть, и
# повторять её — надеяться, что на этот раз послушается.
#
# Признак у всех таких ответов один: модель говорит про ИСХОДНИК, а не
# про событие. Настоящий пересказ слов «текст», «статья», «источник» не
# содержит — ему незачем. Поэтому упоминание исходника отбрасывает весь
# ответ целиком: пропавшая пометка к событию ничего не стоит, а
# служебная реплика в канале стоит дорого.
META_MARKS = (
    "в тексте", "в статье", "в заметке", "в источнике", "в сообщении",
    "в предоставленн", "текст не содержит", "статья не содержит",
    "нет информации", "не содержится", "недостаточно информации",
    "не могу", "пустая строка", "пустую строку",
)


def is_meta(text: str) -> bool:
    """Ответ про исходник, а не про событие"""
    low = (text or "").lower()
    return any(mark in low for mark in META_MARKS)


def _no_intro(text: str) -> str:
    text = (text or "").strip().strip("\"«»").strip()
    head, sep, rest = text.partition(":")
    if sep and rest.strip() and len(head) <= 80 and "." not in head \
            and any(word in head.lower() for word in INTRO_WORDS):
        return rest.strip()
    return text


# Отказы модели бывают двух родов, и путать их нельзя. Сеть моргнула —
# завтра соберётся само, беспокоить незачем. А доступ закрыт или
# кончились деньги — не пройдёт никогда, и каждый день молчания стоит
# выпуска.
BLOCKED_KEY = "ai_blocked"
BLOCKED_MARKS = ("permission", "credit", "billing", "authentication",
                 "invalid_api_key", "quota", "403", "401")


def _is_blocked(error) -> bool:
    """Отказ, который сам не рассосётся."""
    text = f"{type(error).__name__} {error}".lower()
    return any(mark in text for mark in BLOCKED_MARKS)


async def alert_if_blocked(bot) -> bool:
    """Сказать владелице, что модель недоступна. Раз в сутки, не чаще.

    Чаще — и предупреждение превратится в шум, который перестают
    читать; реже — и день пройдёт впустую.
    """
    if not config.ADMIN_ID:
        return False
    raw = await database.get_setting(BLOCKED_KEY) or ""
    if "|" not in raw:
        return False
    day, detail = raw.split("|", 1)
    today = (await _local_now()).strftime("%Y-%m-%d")
    if day != today:
        return False
    if (await database.get_setting("ai_blocked_told") or "") == today:
        return False

    await database.set_setting("ai_blocked_told", today)
    try:
        await bot.send_message(
            config.ADMIN_ID,
            "⚠️ <b>Модель не отвечает, и сама это не исправит</b>\n\n"
            f"<code>{detail[:200]}</code>\n\n"
            "Без неё выпуск выходит без сводки — одни заголовки, — а "
            "обзор генетики не выходит вовсе.\n\n"
            "Проверьте console.anthropic.com → Plans &amp; Billing: чаще "
            "всего это кончившиеся средства или отозванный ключ.")
        return True
    except Exception as e:
        logging.warning(f"Предупреждение о модели не ушло: {e}")
        return False


def _stock_left(published: int, total: int) -> str:
    """Сколько в разделе осталось неопубликованного.

    Отрицательного остатка не бывает — а «осталось -1» в отчёте было.
    Прятать это за нулём нельзя: расхождение само по себе сигнал.

    Причина у него одна. Дважды один материал в журнал не ляжет —
    там первичный ключ по разделу и номеру, — значит, опубликованное
    УДАЛИЛИ из справочника задним числом. Так и пишем: «лишние
    публикации» звучало бы как повтор, которого быть не может.
    """
    left = (total or 0) - (published or 0)
    if left > 0:
        return f"осталось {left}"
    if left == 0:
        return "справочник закончился"
    return f"справочник закончился, удалено после публикации: {-left}"


@router.message(F.text.in_({"/aicheck", "/ai"}))
async def ai_check(message: Message):
    """Работает ли ключ модели — одним крошечным запросом.

    Нужна после пополнения счёта: иначе о том, вернулся доступ или нет,
    узнаёшь только наутро, по тому, вышла сводка или не вышла.
    """
    if not config.is_admin(message.from_user.id):
        return

    note = await message.answer("Проверяю ключ…")
    try:
        import translator
        verdict = await translator.check_key()
    except Exception as e:
        verdict = f"проверка не прошла: {type(e).__name__}: {e}"

    works = "рабочий" in verdict
    if works:
        # Доступ вернулся — снимаем тревогу, чтобы не висела.
        await database.set_setting(BLOCKED_KEY, "")
        await database.set_setting("ai_blocked_told", "")

    lines = [("✅ " if works else "⚠️ ") + html.escape(verdict)]
    if works:
        lines.append("")
        lines.append("Сводка и обзор генетики соберутся в свой час сами — "
                     "перезапускать ничего не нужно.")
        lines.append("")
        lines.append("<i>Проверить прямо сейчас, не дожидаясь утра: "
                     "<code>/digest сводка</code></i>")
    else:
        lines.append("")
        lines.append("Пока так, выпуск выходит без сводки — одни "
                     "заголовки, — а обзор генетики не выходит вовсе.")

    try:
        await note.edit_text("\n".join(lines))
    except Exception:
        await message.answer("\n".join(lines))


async def _summary(headlines: str, prompt: str, key: str, what: str) -> str:
    """Несколько строк о том, что стоит за заголовками. Пусто — не вышло.

    Одна и та же работа на любую тему: заголовки внутрь, связный текст
    наружу. Раз в сутки на тему — ответ кладётся в настройку с датой,
    иначе каждый показ поста стоил бы обращения к модели.
    """
    if not headlines.strip():
        return ""

    today = (await _local_now()).strftime("%Y-%m-%d")
    saved = await database.get_setting(key) or ""
    if saved.startswith(today + "|"):
        return saved.split("|", 1)[1]

    try:
        import block4_claude
        client = block4_claude.claude_client
    except Exception as e:
        logging.warning(f"Сводка: клиент недоступен: {e}")
        return ""
    if client is None:
        return ""

    try:
        answer = await client.messages.create(
            model=SUMMARY_MODEL, max_tokens=SUMMARY_MAX,
            system=prompt,
            messages=[{"role": "user", "content": headlines[:4000]}])
        text = _no_intro(answer.content[0].text or "")
        # Та же защита, что и у теннисных пересказов: модель, которой
        # нечего сказать, вместо молчания пишет об этом предложение, и
        # оно уходит в канал как сводка дня.
        if is_meta(text):
            logging.info(f"Сводка «{what}» отброшена как служебная: {text[:80]}")
            text = ""
    except Exception as e:
        # Молчим в канале, но говорим владелице: иначе сводка пропадёт
        # незаметно и причина останется только в логах Render.
        logging.error(f"Сводка «{what}» не собралась: {type(e).__name__}: {e}")
        await database.set_setting(
            "digest_last_error",
            f"сводка «{what}»: {type(e).__name__}: {str(e)[:120]}")
        if _is_blocked(e):
            # Отказ, который сам не пройдёт. Запись в настройку тут не
            # помогает: её видно только тому, кто откроет /digest, — а
            # поводов открывать нет, пока не заметишь пропажу.
            await database.set_setting(
                BLOCKED_KEY, f"{(await _local_now()).strftime('%Y-%m-%d')}|"
                             f"{type(e).__name__}: {str(e)[:200]}")
        return ""

    if text:
        await database.set_setting(key, f"{today}|{text}")
        # Получилось — значит доступ вернулся. Снимаем тревогу сами,
        # иначе она будет висеть до перезапуска и врать.
        if await database.get_setting(BLOCKED_KEY):
            await database.set_setting(BLOCKED_KEY, "")
            await database.set_setting("ai_blocked_told", "")
            logging.info("Доступ к модели восстановился")
    return text


async def _news_summary(headlines: str) -> str:
    return await _summary(headlines, SUMMARY_PROMPT, SUMMARY_KEY, "новости")


# ---------------------------------------------------------------------
# ГЕНЕТИКА
# ---------------------------------------------------------------------
#
# Обзор устроен как деловой: те же заголовки, тот же разбор — но тема
# требует двух вещей, которых нет в экономике.
#
# Первое: источники англоязычные, потому что термины в переводе плывут.
# Значит, сводка — единственное место, где читатель вообще поймёт, о чём
# речь, и её задача не пересказать заголовки, а объяснить смысл.
#
# Второе: это медицина. Ни диагнозов, ни советов сдать анализ, ни
# «учёные доказали» — исследование на мышах не лечит людей, и канал не
# вправе намекать на обратное.

GEN_SUMMARY_KEY = "digest_genetics_summary"
GEN_WATCH_KEY = "genetics_watch"         # что отмечать особо
GEN_SEEN_KEY = "genetics_seen"           # о чём уже сообщали лично

# Слова, ради которых ленту и читают внимательно. Список правится
# командой: интерес меняется, а деплой ради строки — глупость.
GEN_WATCH_DEFAULT = [
    "BRCA", "BRCA1", "BRCA2", "PALB2", "CHEK2",
    "hereditary breast", "ovarian cancer", "PARP", "olaparib",
    "founder mutation",
]

# «И похожие» — это не про перечисление, а про форму записи: 5382insC,
# 185delAG, 6174delT устроены одинаково, и таких вариантов сотни.
# Правило ловит их все, включая те, о которых мы ещё не слышали.
MUTATION = re.compile(
    r"\b\d{2,5}(?:_\d{2,5})?\s?(?:ins|del|dup)[A-Za-z]{0,4}\b", re.I)


async def gen_watch() -> list:
    raw = await database.get_setting(GEN_WATCH_KEY)
    if not raw:
        return list(GEN_WATCH_DEFAULT)
    try:
        items = json.loads(raw)
        return [str(x) for x in items] if isinstance(items, list) \
            else list(GEN_WATCH_DEFAULT)
    except (ValueError, TypeError):
        return list(GEN_WATCH_DEFAULT)


def gen_hits(line: str, watch: list) -> list:
    """Что из отслеживаемого встретилось в строке"""
    low = line.lower()
    found = [word for word in watch if word.lower() in low]
    found += [m.group(0) for m in MUTATION.finditer(line)]
    # Порядок как в списке, без повторов: «BRCA» и «BRCA1» в одном
    # заголовке — одна находка для человека, а не две.
    out = []
    for word in found:
        if not any(word.lower() in seen.lower() or seen.lower() in word.lower()
                   for seen in out):
            out.append(word)
    return out


def gen_sort(lines: list, watch: list) -> list:
    """Отмеченное — наверх, остальное в прежнем порядке"""
    marked = [line for line in lines if gen_hits(line, watch)]
    rest = [line for line in lines if not gen_hits(line, watch)]
    return marked + rest
GEN_HEADLINES = 3                        # больше в пост не влезает

GEN_PROMPT = (
    "Ты редактор телеграм-канала, который ведёт врач-генетик. "
    "Читатели — обычные люди без медицинского образования.\n\n"
    "Из англоязычных заголовков ниже сделай короткую сводку на русском: "
    "2–3 предложения о том, что произошло и почему это важно.\n\n"
    "Правила:\n"
    "— пиши только о том, что есть в заголовках, ничего не додумывай;\n"
    "— объясняй термины простыми словами: читатель не знает, что такое "
    "экзом или CRISPR;\n"
    "— никаких советов сдать анализ, принять препарат или обратиться к "
    "врачу — это медицинская рекомендация, её давать нельзя;\n"
    "— не превращай исследование в вывод: работа на клетках или мышах "
    "не означает лечения для людей, так и пиши;\n"
    "— без «учёные доказали» и сенсационного тона;\n"
    "— обычный текст без разметки."
)


async def _genetics_text() -> str:
    """Заголовки по генетике из всех стран, сколько поместится в пост"""
    lines = []
    for key in ("gen_us", "gen_il", "gen_kr", "gen_cn"):
        got = await database.get_daily_news(key)
        content = (got[0] if isinstance(got, (tuple, list)) else got) or ""
        lines += [x for x in content.split("\n") if x.strip()]
    return "\n".join(lines[:GEN_HEADLINES * 3])


# Только путешествия. Помощь со звонком отвечает на вопрос, который
# возникает в чужой стране, — и больше нигде. Под новостями и генетикой
# она выглядела бы как реклама, пришитая ко всему подряд, а такое
# перестают замечать целиком.
CALL_SECTIONS = ("travel",)
CALL_KEY = "digest_call_sections"


async def _call_row(section: str):
    """«Помощь со звонком» под публикацией — там, где вопрос возникает"""
    raw = await database.get_setting(CALL_KEY)
    allowed = [x.strip() for x in raw.split(",") if x.strip()] \
        if raw else list(CALL_SECTIONS)
    if section not in allowed:
        return None
    try:
        import lang
        url = lang.call_url()
    except Exception:
        return None
    if not url:
        return None
    return [InlineKeyboardButton(text="📞 Помощь со звонком", url=url)]


# Страна поста — язык, на котором там говорят, если он у нас есть.
# Названия берём так, как они стоят в заголовке путешествий
# («Живерни · 🇫🇷 Франция»), по подстроке.
#
# Турции, Италии и Испании здесь нет намеренно: обещать урок языка,
# которого мы не записали, хуже, чем промолчать. Для таких стран кнопка
# ведёт на общий выбор — там есть английский, и в поездке он выручает.
TRAVEL_LANGS = {
    "Франция": "fr", "Монако": "fr",
    "Израиль": "he",
    "Великобритания": "en", "Англия": "en", "Шотландия": "en",
    "Ирландия": "en", "США": "en", "Канада": "en",
    "Австралия": "en", "Новая Зеландия": "en",
}


async def _lang_row(section: str, title: str = ""):
    """«Язык в поездке» — под постом про место, куда человек собрался.

    Уроки собраны как раз под дорогу: аэропорт, отель, такси, аптека,
    касса. Но попасть в них можно было только из меню бота, с восьми
    тем вглубь, — то есть тот, кто читает про Стамбул в канале, о них
    не знал вовсе.

    Страна известна из заголовка, и когда её язык у нас записан,
    ссылка ведёт прямо к нему: человек нажал под постом про Францию и
    выбирать из трёх языков уже не должен.
    """
    if section != "travel":
        return None
    username = await database.get_setting(BOT_KEY)
    if not username:
        return None
    code = next((c for name, c in TRAVEL_LANGS.items() if name in (title or "")), "")
    payload = f"lang_{code}" if code else "lang"
    return [InlineKeyboardButton(
        text="🎧 Язык в поездке",
        url=f"https://t.me/{username.lstrip('@')}?start={payload}")]


# Подпись одна на все разборы. Раньше их было две — «📊 Как это касается
# меня» под новостями и «🧬 Как это касается меня» под генетикой, — и за
# ними стояли два разных списка. Читателю это две двери с одинаковой
# надписью: нажав под новостями, он не узнает, что генетика существует.
LEARN_LABEL = "📊 Как это касается меня"


async def _learn_row(kind: str = ""):
    """«Как это касается меня» — под постом, где вопрос уже возник.

    kind открывает разбор своего вида сразу: под генетикой — генетику.
    Пусто — общий список, как под утренними новостями.

    Вопрос у человека есть: он прочитал про ставку или про мутацию и не
    понял, что ему с этим делать. Кнопка ловит его ровно в этот момент и
    ведёт в общий разбор — экономика, генетика и книги одним списком.

    Нет ни одного собранного разбора — нет и кнопки: пустой список хуже
    отсутствующей кнопки, человек нажал и попал в никуда.
    """
    try:
        import tree
        if not await tree.all_trees():
            return None
    except Exception:
        return None
    return [InlineKeyboardButton(
        text=LEARN_LABEL,
        callback_data=f"learn_{kind}" if kind else "learn_open")]


async def _eco_row():
    """Под утренними новостями — та же кнопка, что и везде."""
    return await _learn_row()


async def _explain_row():
    """Кнопка «что это значит» — там, где вопрос уже возник.

    Разбор ведёт от новости к объяснению; предлагать его на пустом месте
    бессмысленно, а сразу после заголовка про мутацию — ровно вовремя.
    """
    import tree
    if not await tree.tree():
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🌳 Что это значит?",
                             callback_data="tree_open")]])


async def _gen_row():
    """Под генетикой — та же подпись, но открывается генетика.

    Когда-то под новостями и под генетикой стояли две кнопки с
    одинаковой подписью и разным содержимым, и половину разборов
    читатель не находил никогда. Их свели в одну, и находиться стало
    всё — но ценой того, что пришедший из поста про мутацию попадал в
    список, где между генетикой лежат экономика и книги.

    Теперь подпись по-прежнему одна, а открывается то, о чём человек
    только что читал. Остальное не спрятано: внутри списка стоит
    «Другие разборы» и ведёт в общий.
    """
    return await _learn_row("g")


async def _genetics_rows(bot):
    """Клавиатура под постом генетики.

    Вынесено из сборки выпуска отдельно не ради красоты: обе кнопки
    пропадают молча. Разбор — когда дерево не опубликовано, клуб — когда
    не задана ссылка, и в обоих случаях в канале просто нечего нажать.
    Так уже было: кнопка разбора существовала в коде, а под постом её не
    видели месяцами.

    Кнопку помощи со звонком сюда не ставим — она для путешествий, так и
    было сказано.

    Вместо клуба — расшифровка. Подпись «Спросить про анализы» вела в
    общий чат: человек с заключением на руках приходил туда и ждал,
    пока кто-нибудь ответит. Кнопка обещала разбор его бумаги, а
    давала чужую переписку. Теперь она делает то, что написано, а в
    конце разбора сам же зовёт к живым людям — там этот вопрос и
    решается.
    """
    return [row for row in (await _gen_row(),
                            await _decode_row()) if row]


async def _decode_row():
    """«Расшифровать результаты» — под постом про медицину.

    Кнопка-ссылка, а не callback: читатель мог прийти из репоста и о
    боте не знать.
    """
    username = await database.get_setting(BOT_KEY)
    if not username:
        return None
    return [InlineKeyboardButton(
        text="🔬 Расшифровать результаты",
        url=f"https://t.me/{username.lstrip('@')}?start=decode")]


async def gen_alert(bot) -> int:
    """Сказать владелице лично о том, что она просила не пропускать.

    В канале отмеченная новость стоит между курсами и погодой, и её
    легко пролистать. Личное сообщение приходит один раз на заголовок:
    повторять о том же — быстрый способ научить человека не читать.
    """
    watch = await gen_watch()
    lines = [x for x in (await _genetics_text()).split("\n") if x.strip()]
    if not lines or not config.ADMIN_ID:
        return 0

    seen = set((await database.get_setting(GEN_SEEN_KEY) or "").split("|"))
    fresh = []
    for line in lines:
        hits = gen_hits(line, watch)
        if not hits:
            continue
        mark = hashlib.sha1(line.encode("utf-8")).hexdigest()[:10]
        if mark in seen:
            continue
        fresh.append((line, hits, mark))

    if not fresh:
        return 0

    import news_fetcher
    body = ["🧬 <b>По вашим меткам</b>", ""]
    for line, hits, _ in fresh[:5]:
        body.append(f"⭐ {line}")
        body.append(f"    <i>{', '.join(hits)}</i>")
    body += ["", "<i>Это не разбор и не рекомендация — только то, что "
             "попало под метки. Список: /следить</i>"]

    try:
        await bot.send_message(config.ADMIN_ID, "\n".join(body),
                               disable_web_page_preview=True,
                               reply_markup=await _explain_row())
    except Exception as e:
        logging.warning(f"Метки генетики не отправились: {e}")
        return 0

    seen.update(mark for _, _, mark in fresh)
    # Держим последние двести: список растёт каждый день, а помнить
    # прошлогодние заголовки незачем.
    await database.set_setting(GEN_SEEN_KEY,
                               "|".join(list(seen)[-200:]))
    return len(fresh)


@router.message(F.text.regexp(r"^/следить"))
async def watch_command(message: Message):
    """Что отмечать в ленте генетики"""
    if not config.is_admin(message.from_user.id):
        return

    parts = (message.text or "").split(maxsplit=1)
    items = await gen_watch()

    if len(parts) < 2:
        lines = ["🧬 <b>Метки в новостях генетики</b>", ""]
        lines += [f"• {html.escape(word)}" for word in items]
        lines += ["", "Плюс любые мутации вида <code>5382insC</code>, "
                  "<code>185delAG</code> — они ловятся по форме записи, "
                  "перечислять их не нужно.", "",
                  "Добавить: <code>/следить + TP53</code>\n"
                  "Убрать: <code>/следить - PARP</code>"]
        await message.answer("\n".join(lines))
        return

    body = parts[1].strip()
    if body.startswith("+"):
        word = body[1:].strip()[:40]
        if word and word.lower() not in [x.lower() for x in items]:
            items.append(word)
            await database.set_setting(GEN_WATCH_KEY,
                                       json.dumps(items, ensure_ascii=False))
        await message.answer(f"✅ Слежу за: {html.escape(word)}")
        return

    if body.startswith("-"):
        word = body[1:].strip()
        items = [x for x in items if x.lower() != word.lower()]
        await database.set_setting(GEN_WATCH_KEY,
                                   json.dumps(items, ensure_ascii=False))
        await message.answer(f"Убрала: {html.escape(word)}")
        return

    await message.answer("Нужно <code>/следить + слово</code> или "
                         "<code>/следить - слово</code>")


async def _genetics_post() -> str:
    """Блок «Генетика» для утреннего выпуска. Пусто — блока не будет.

    Без сводки блок не выходит вовсе: голый список английских заголовков
    в русском канале — это не материал, а ссылки, которые никто не
    откроет.
    """
    headlines = await _genetics_text()
    if not headlines:
        return ""

    watch = await gen_watch()
    lines = gen_sort([x for x in headlines.split("\n") if x.strip()], watch)

    prompt = GEN_PROMPT
    if any(gen_hits(line, watch) for line in lines[:GEN_HEADLINES]):
        # Модель сама не знает, что для этого канала важнее: наследственные
        # опухоли ведёт врач-генетик, и с них начинается разговор.
        prompt += ("\n\nЕсли среди заголовков есть наследственные опухоли, "
                   "гены BRCA и подобные или конкретные мутации — начни "
                   "именно с них.")

    summary = await _summary("\n".join(lines), prompt, GEN_SUMMARY_KEY,
                             "генетика")
    if not summary:
        return ""

    import news_fetcher
    # Отмеченное помечаем и для читателя: в ленте из трёх строк это
    # единственный способ показать, какая из них не проходная.
    shown = []
    for line in lines[:GEN_HEADLINES]:
        hits = gen_hits(line, watch)
        shown.append(("⭐ " + line) if hits else line)
    head = "\n".join(shown)
    return (f"⚕️ *Новости медицины*\n\n{news_fetcher._escape_markdown(summary)}\n\n"
            f"*Источники:*\n{head}")


def _sources_html(headlines: str) -> str:
    """Ссылки из markdown-строк ленты — для служебных экранов на HTML.

    Лента приходит в markdown, а служебные сообщения бот шлёт в HTML:
    без перевода читатель увидел бы квадратные скобки вместо ссылок.
    """
    # Срез по ТРЁМ НЕПУСТЫМ, а не по трём строкам: пустая строка в ленте
    # съедала место источника, и настоящая ссылка до экрана не доходила.
    out = []
    for line in headlines.split("\n"):
        if len(out) >= GEN_HEADLINES:
            break
        # Маркер снимаем ПЕРЕД разбором. Лента отдаёт строки вида
        # «• [заголовок](ссылка)», а разбор искал строку, начинающуюся
        # со скобки: маркер ему мешал, совпадения не было, и строка
        # уходила в запасную ветку — та приписывала второй маркер.
        # В служебном экране светилось «• •».
        line = line.strip().lstrip("•").lstrip("-").strip()
        if not line:
            continue
        match = re.match(r"\[(.+?)\]\((https?://[^)]+)\)", line)
        if match:
            out.append(f'• <a href="{html.escape(match.group(2))}">'
                       f'{html.escape(match.group(1))}</a>')
        else:
            out.append(f"• {html.escape(line)}")
    return "\n".join(out)


async def _news_post() -> str:
    """Утренние новости: сводка, а под ней заголовки со ссылками.

    Пусто — значит выпуск не состоится: «новостей нет» в новостном слоте
    хуже, чем его отсутствие.
    """
    headlines = await _news_text(await _news_country())
    if not headlines:
        return ""

    summary = await _news_summary(headlines)
    if not summary:
        return headlines
    # Выпуск разбирается как Markdown: звёздочка или подчёркивание внутри
    # сводки уронили бы всё сообщение, а не только строку.
    import news_fetcher
    return (f"{news_fetcher._escape_markdown(summary)}\n\n"
            f"*Подробности:*\n{headlines}")


def _sport_fact(index: int) -> str:
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "data", "sport_facts.json"), encoding="utf-8") as f:
            facts = json.load(f).get("facts") or []
    except Exception as e:
        logging.error(f"Спортивные факты не читаются: {e}")
        return ""
    return facts[index % len(facts)]["text"] if facts else ""


# =====================================================================
# ГОТОВНОСТЬ К ПУБЛИКАЦИИ
#
# Буфер — не отдельное хранилище, а состояние материала. Вещь, которая
# не проходит проверку, не публикуется и показывается владельцу с
# причиной; исправил — публикуется сама, ничего не нажимая. Отдельный
# список черновиков пришлось бы поддерживать вручную, и он разошёлся бы
# с действительностью в первую же неделю.
# =====================================================================

# Разделы, где пост без фотографии бессмыслен. Место без снимка — это
# заметка, а не публикация; глава по генетике без картинки — нормально.
NEEDS_PHOTO = {"travel"}

# Разделы, где длинный текст под фото не ждёт сокращения, а выходит
# так же, как утренний выпуск: фото с началом текста, продолжение —
# следующим сообщением, кнопки под концом. Новости медицины берутся из
# чужих постов, и почти все они длиннее 1024 знаков: 22.12.2026 в
# очереди стояли двенадцать, все отбракованы, и раздел не вышел.
# Рекламных пометок здесь нет, поэтому разрыв поста ничего не ломает
# (у книг пометка обязана стоять в самом объявлении — там режем).
SPLIT_OK = {"genetics"}


def _plural(n: int, one: str, few: str, many: str) -> str:
    """«1 знак», «904 знака», «905 знаков». Русские числительные требуют
    согласования, и «на 904 знаков» выдаёт машину так же верно, как
    опечатка."""
    n = abs(n) % 100
    if 11 <= n <= 14:
        return many
    n %= 10
    if n == 1:
        return one
    if 2 <= n <= 4:
        return few
    return many


def readiness(section: str, built) -> str:
    """Пусто, если публиковать можно. Иначе — причина, понятная человеку."""
    title, text, photo, video, link = built
    body = (text or title or "").strip()

    if not body:
        return "текст пустой"

    limit = MAX_CAPTION if (photo or video) and section not in SPLIT_OK else MAX_MESSAGE
    if len(body) > limit:
        over = len(body) - limit
        what = "подписи под фотографией" if (photo or video) else "сообщения"
        word = _plural(over, "знак", "знака", "знаков")
        return f"текст длиннее {what} на {over} {word} — нужно сократить"

    if section in NEEDS_PHOTO and not (photo or video):
        return "нет фотографии"

    return ""


SLOT_SECTION = {"genetics": "genetics", "travel": "travel",
                "dinner": "recipes", "books": "books"}

DINNER_LEAD = "🍳 Что приготовить на ужин"
SPORT_LEAD = "🏅 Спортивный факт дня"


# Почему раздел сегодня не вышел. Планировщик возвращает причину
# строкой, но она оседала в логе Render, куда владелица не смотрит: со
# стороны это выглядело как «теннис просто пропал». Теперь причина
# живёт сутки в настройке и видна в кабинете.
WHY_KEY = "digest_why_"


async def slot_outcome(slot: str):
    """(день, причина) последнего разбора полётов по разделу"""
    raw = await database.get_setting(WHY_KEY + slot) or ""
    day, _, why = raw.partition("|")
    return (day, why) if why else ("", "")


# Чем начинается строка, когда раздел не вышел. Остальные её виды —
# это отчёт об удаче, и беспокоить ими некого.
FAILED = ("ошибка", "банк", "у задачи", "канал", "публиковать", "нет ",
          "фактов нет", "новостей нет")


async def _tell_owner_silent(bot: Bot, slot: str, why: str):
    """Сказать владелице, что раздел сегодня промолчал и почему.

    Причина и раньше записывалась — но в настройку, которую надо пойти
    и открыть. Со стороны это выглядело как «задача дня просто
    пропала»: в канале тишина, в боте тишина, а объяснение лежит в
    месте, о котором надо знать.

    Один раз на раздел в день. Планировщик просыпается каждые пять
    минут, и неудача повторяется десятками — письмо о ней должно
    прийти однажды, иначе его перестанут читать.
    """
    if not config.ADMIN_ID:
        return
    title = SECTION_TITLES.get(SLOT_SECTION.get(slot, slot)) \
        or SLOT_TITLES.get(slot) or slot
    body = [f"🔕 <b>{html.escape(title)}</b> сегодня не вышел.",
            "", html.escape(why)]
    if slot == "puzzle":
        try:
            import puzzle_daily
            body += ["", html.escape(
                puzzle_daily.health_line(await puzzle_daily.health()))]
        except Exception as e:
            logging.warning(f"Состояние банка задач не прочиталось: {e}")
    try:
        await bot.send_message(config.ADMIN_ID, "\n".join(body))
    except Exception as e:
        logging.info(f"Письмо о молчании раздела не ушло: {e}")


async def publish_slot(bot: Bot, force: str = None) -> str:
    """Публикует то, что положено по времени. Строка — для лога."""
    box = {}
    result = await _publish_slot(bot, force, box)
    slot = box.get("slot")
    if slot and result != "не время":
        try:
            day = (await _local_now()).strftime("%Y-%m-%d")
            was = await database.get_setting(WHY_KEY + slot) or ""
            await database.set_setting(WHY_KEY + slot, f"{day}|{result}")
            if result.startswith(FAILED) and was != f"{day}|{result}":
                await _tell_owner_silent(bot, slot, result)
        except Exception as e:
            logging.warning(f"Причина по разделу {slot} не записалась: {e}")
    return result


async def _publish_slot(bot: Bot, force: str = None, box: dict = None) -> str:
    """Та же работа. Отдельной функцией — чтобы обёртка выше знала, о
    каком разделе речь: причина нужна вместе с его именем.

    force выпускает названный слот немедленно: сетка ждёт своего часа,
    а пропущенное утро иначе не вернуть до следующего дня.
    """
    if force:
        due = next(((s, g) for _, s, g in SCHEDULE if s == force), None)
    else:
        due = await _due_slot()
    if not due:
        return "не время"
    slot, greeting = due
    if box is not None:
        box["slot"] = slot

    chat, thread = await _target()
    if not chat:
        return "канал не задан"

    # Если модель закрыта, сказать об этом важнее, чем выпустить ещё
    # один урезанный пост: иначе владелица узнаёт о пропаже по самой
    # пропаже, через день или три.
    try:
        await alert_if_blocked(bot)
    except Exception as e:
        logging.warning(f"Проверка доступа к модели не прошла: {e}")

    # Новости и спорт живут вне разделов дайджеста, поэтому идут отдельно.
    if slot == "morning":
        news = await _news_post()
        if not news:
            # Молчание без объяснения — то, из-за чего утро пропало
            # незамеченным. Причина теперь видна в /digest.
            await database.set_setting(
                "digest_last_error",
                "утро: лента новостей пуста — сборщик ещё не отработал "
                "или страна задана неверно")
            logging.warning("Дайджест: утренних новостей нет — выпуск пропущен")
            return "новостей нет"
        parts = [f"☀️ {greeting}"]
        if (await database.get_setting(MOTTO_KEY) or "").strip().lower() != "нет":
            # Курсивом и отдельной строкой: это не новость, и мешать её с
            # заголовками нельзя.
            parts.append(f"_{_motto(await _local_now())}_")
        parts.append(news)

        # Медицина уехала из утреннего выпуска в свой слот на 09:00.
        #
        # Она шла здесь же, вторым постом следом за утром, и выходила в
        # 08:04 — то есть мимо сетки. В расписании канала её час стоял
        # один, а в ленте она появлялась в другой: владелица видела
        # «Генетика, 08:04» и справедливо считала, что сетка не
        # сработала. Теперь слот один и час один.
        #
        # Заодно это чинит паузу: раздел, выходящий мимо сетки,
        # выключением слота не останавливался.

        # Курсы и индексы держим отдельно от остального текста: в канал
        # они уходят картинкой, и повторять те же цифры подписью значит
        # занять ими место, которого в подписи всего 1024 знака. А в
        # личную рассылку картинка не идёт — там текст остаётся
        # единственным носителем цифр, и выбрасывать его нельзя.
        money = []
        try:
            import fx_rates
            rates = await fx_rates.morning_block()
            if rates:
                money.append(rates)
        except Exception as e:
            logging.warning(f"Дайджест: курсы к утру не подоспели: {e}")

        # Индексы после курсов: валюта касается каждого, а биржа —
        # тех, кто дочитал.
        try:
            import indices
            board = indices.morning_block(await indices.fetch_series())
            if board:
                money.append(board)
        except Exception as e:
            logging.warning(f"Дайджест: индексы не подоспели: {e}")

        # Экономический разбор пересобирается каждое утро: он про
        # сегодняшние события, и вчерашний в нём бесполезен так же, как
        # вчерашняя газета. Публикуем сразу — вычитывать ежедневное
        # владелице некогда, а запреты в промпте те же.
        try:
            import tree
            fresh, problem = await tree.build("e")
            if problem:
                logging.info(f"Разбор экономики не собрался: {problem}")
            else:
                await tree.save_tree(fresh, "live", "e")
        except Exception as e:
            logging.warning(f"Разбор экономики не собрался: {e}")
        # В личку уходит весь текст, цифрами включительно: картинки там
        # нет, и без них человек остался бы без курсов вовсе.
        text = "\n\n".join(parts + money)
        # Тем, кто подписался лично: утренний блок и генетика отдельно —
        # человек выбирал их по отдельности, и слать одно вместо другого
        # значит не услышать его выбор.
        try:
            import subs
            await subs.deliver(bot, "morning", text)
        except Exception as e:
            logging.warning(f"Личная рассылка утра не прошла: {e}")

        # Курсы и индексы картинкой. Столбики ▁▂▃ в тексте выглядели на
        # каждом экране по-своему: в шрифте телефона половины этих знаков
        # нет, система подставляет чужие, и у одного читателя выходил
        # график, а у другого — белые кирпичи вразнобой. Картинка
        # одинакова везде, и на ней видно подписанную шкалу, которой у
        # столбиков быть не могло.
        try:
            import rates_card
            picture = await rates_card.morning_card()
        except Exception as e:
            logging.warning(f"Дайджест: карточка курсов не собралась: {e}")
            picture = b""

        rows = [row for row in (await _weather_row(), await _eco_row(),
                                await _marks_row(),
                                await _club_row("morning", bot)) if row]
        keyboard = InlineKeyboardMarkup(inline_keyboard=rows) if rows else None

        async def _out(body: str, pic: bytes) -> list:
            """Выпуск в канал. Возвращает ушедшие сообщения.

            Картинка и текст — одно сообщение, а не два: читатель
            листает ленту, и подпись под картинкой он увидит, а
            следующий пост с тем же временем прочтёт как повтор.
            Кнопки тоже одни, и висят они там же, где текст.

            Подпись в телеграме обрезана 1024 знаками. Когда выпуск
            длиннее, остаток идёт вторым сообщением, и клавиатура
            переезжает к нему: кнопка должна стоять под концом поста,
            а не под его серединой.
            """
            if not pic:
                return [await bot.send_message(
                    chat, body[:MAX_MESSAGE], message_thread_id=thread,
                    parse_mode="Markdown", disable_web_page_preview=True,
                    reply_markup=keyboard)]

            from aiogram.types import BufferedInputFile
            head, rest = _split_by_paragraph(body)
            out = [await bot.send_photo(
                chat, BufferedInputFile(pic, filename="kursy.png"),
                caption=head, parse_mode="Markdown",
                message_thread_id=thread,
                reply_markup=None if rest else keyboard)]
            if rest:
                out.append(await bot.send_message(
                    chat, rest[:MAX_MESSAGE], message_thread_id=thread,
                    parse_mode="Markdown", disable_web_page_preview=True,
                    reply_markup=keyboard))
            return out

        # Цифры в подписи не повторяем: они на картинке, крупнее и с
        # графиком. Если картинки нет — текст выходит как раньше, со
        # всеми цифрами: без неё и без них утро осталось бы без курсов.
        try:
            posted = await _out("\n\n".join(parts) if picture else text, picture)
        except Exception as e:
            logging.error(f"Дайджест: утренний выпуск не вышел: {e}")
            if not picture:
                return f"ошибка: {e}"
            # Картинка не прошла — отказываться от утра из-за неё нельзя.
            try:
                posted = await _out(text, b"")
            except Exception as e2:
                logging.error(f"Дайджест: утро не вышло и текстом: {e2}")
                return f"ошибка: {e2}"
        sent = posted[0]
        await _mark_slot(slot)
        # Новости и курсы — самое полезное из всего, что выходит за день,
        # и до группы они не доходили: дубль звали только из раздельных
        # публикаций, а утренний выпуск идёт своим путём.
        for message in posted:
            await _mirror(bot, chat, message.message_id, "morning")

        # Личная подборка. Кто отметил свои слова — получает те строки
        # ленты, где они встретились. После публикации, а не до: канал
        # первым, личное следом.
        try:
            import markers
            await markers.sweep(bot, "утренние новости",
                                markers.headlines(news))
        except Exception as e:
            logging.warning(f"Подборка по утренним новостям не прошла: {e}")

        # «Что в мире» — отдельным постом по тем же причинам, что и
        # генетика: своя тема, свой читатель и своя клавиатура, которой
        # у блока внутри поста быть не может. Молчит, когда тем не
        # задано или за сутки по ним ничего существенного.
        try:
            import world
            world_text = await world.post()
        except Exception as e:
            logging.warning(f"Дайджест: «Что в мире» не собралось: {e}")
            world_text = ""
        if world_text:
            await asyncio.sleep(3.2)
            try:
                world_sent = await bot.send_message(
                    chat, world_text[:MAX_MESSAGE],
                    message_thread_id=thread,
                    disable_web_page_preview=True,
                    reply_markup=(InlineKeyboardMarkup(inline_keyboard=[row])
                                  if (row := await _club_row("morning", bot))
                                  else None))
                await _mirror(bot, chat, world_sent.message_id, "morning")
            except Exception as e:
                # Утро уже вышло — ронять выпуск из-за добавочного поста
                # нельзя: главное в канале есть, и это важнее.
                logging.error(f"Дайджест: «Что в мире» не вышло: {e}")

        return "утренние новости"

    if slot == "results":
        import tennis_alerts
        result = await tennis_alerts.publish_results(bot, chat, thread)
        if not result.startswith("ошибка"):
            await _mark_slot(slot)
        return result

    if slot == "tennis":
        import tennis_alerts
        # Рассылку подписчикам делает сам publish_schedule: там есть
        # текст поста, а здесь была только строка отчёта — и в личку
        # уходило «смотрите в канале» вместо самого расписания.
        result = await tennis_alerts.publish_schedule(bot, chat, thread)
        if "нет" not in result:
            await _mark_slot(slot)
        return result

    if slot == "puzzle":
        import puzzle_daily
        result = await puzzle_daily.publish(bot, chat, thread)
        if not result.startswith(("ошибка", "банк", "у задачи")):
            await _mark_slot(slot)
        else:
            # Причина отказа уходила только в лог Render. Теперь она
            # видна там же, где человек её ищет, — в /digest.
            await database.set_setting("digest_last_error",
                                       f"задача дня: {result}")
        return result

    if slot == "art":
        import art_channel
        result = await art_channel.publish_next(bot)
        # Кончились работы — слот не помечаем: завтра появится новая, и
        # выйти она должна в свой час, а не через день.
        if not result.startswith(("ошибка", "канал", "показаны")):
            await _mark_slot(slot)
        return result

    if slot == "sport":
        try:
            n = int(await database.get_setting("digest_sport_n") or 0)
        except (TypeError, ValueError):
            n = 0
        fact = _sport_fact(n)
        if not fact:
            return "фактов нет"
        try:
            sent = await bot.send_message(chat, f"{SPORT_LEAD}\n\n{fact}",
                                          message_thread_id=thread, parse_mode=None)
        except Exception as e:
            logging.error(f"Дайджест: спортивный факт не вышел: {e}")
            return f"ошибка: {e}"
        await database.set_setting("digest_sport_n", str(n + 1))
        await _mark_slot(slot)
        await _mirror(bot, chat, sent.message_id, "sport")
        return f"спортивный факт №{n + 1}"

    if slot == "politics":
        import politics
        # Ленты обновляем прямо перед выпуском: политика живёт часами,
        # и вчерашний обход к девяти утра уже не новость.
        try:
            await politics.refresh()
        except Exception as e:
            logging.warning(f"Политика: ленты не обновились: {e}")
        text = await politics.post_text()
        if not text:
            # Слот всё равно отмечаем: иначе он весь день будет
            # перебираться заново и забирать очередь у следующих.
            await _mark_slot(slot)
            return "политика: за сутки ничего не нашлось"
        try:
            sent = await bot.send_message(chat, text,
                                          message_thread_id=thread,
                                          disable_web_page_preview=True)
        except Exception as e:
            logging.error(f"Дайджест: политика не вышла: {e}")
            return f"ошибка: {e}"
        await _mark_slot(slot)
        await _mirror(bot, chat, sent.message_id, "politics")
        try:
            import markers
            await markers.sweep(bot, "политика за сутки",
                                await politics.headlines())
        except Exception as e:
            logging.warning(f"Подборка по политике не прошла: {e}")
        return "политика вышла"

    if slot == "genetics":
        # Отмеченное владелица получает отдельно и лично — раньше, чем
        # канал: в ленте из трёх строк своя строка теряется.
        try:
            await gen_alert(bot)
        except Exception as e:
            logging.warning(f"Личное письмо по отмеченному не ушло: {e}")

        # Разбор вопросами пересобирается к самому выпуску и сразу
        # открывается людям — как экономический, по тем же причинам:
        # он про сегодняшние заголовки, и вчерашний в нём бесполезен,
        # а вычитывать ежедневное владелице некогда. Запреты в промпте
        # те же, и они жёстче, чем у экономики: ни диагнозов, ни
        # советов сдавать анализы.
        try:
            import tree
            fresh, problem = await tree.build("g")
            if problem:
                logging.info(f"Разбор медицины не собрался: {problem}")
            else:
                await tree.save_tree(fresh, "live", "g")
        except Exception as e:
            logging.warning(f"Разбор медицины не собрался: {e}")

        try:
            body = await _genetics_post()
        except Exception as e:
            logging.warning(f"Дайджест: обзор медицины не собрался: {e}")
            body = ""
        # Лент сегодня нет — слот не пустует: у раздела есть свой
        # справочник, и статья оттуда лучше тишины. Падаем в общую
        # ветку ниже.
        if body:
            gen_rows = await _genetics_rows(bot)
            try:
                sent = await bot.send_message(
                    chat, body[:MAX_MESSAGE],
                    message_thread_id=thread,
                    parse_mode="Markdown",
                    disable_web_page_preview=True,
                    reply_markup=(InlineKeyboardMarkup(inline_keyboard=gen_rows)
                                  if gen_rows else None))
            except Exception as e:
                logging.error(f"Дайджест: медицина не вышла: {e}")
                return f"ошибка: {e}"
            await _mark_slot(slot)
            await _mirror(bot, chat, sent.message_id, "genetics")
            try:
                import subs
                await subs.deliver(bot, "genetics", body)
            except Exception as e:
                logging.warning(f"Личная рассылка медицины не прошла: {e}")
            try:
                import markers
                await markers.sweep(bot, "новости медицины",
                                    (await _genetics_text()).split("\n"))
            except Exception as e:
                logging.warning(f"Подборка по медицине не прошла: {e}")
            return "новости медицины вышли"

    section = SLOT_SECTION.get(slot)
    if not section:
        return "слот без источника"

    lead = DINNER_LEAD if slot == "dinner" else None
    result = await publish_next(bot, only=section, lead=lead, farewell=greeting)
    if not result.startswith(("ошибка", "канал", "публиковать")):
        await _mark_slot(slot)
    return result


async def _try_slot(bot: Bot, want: str = None) -> str:
    """Выпустить слот и, если он упал, сказать где.

    Планировщик ловит ошибку сам и живёт дальше — это правильно, канал не
    должен замолкать целиком из-за одного раздела. Но при ручном запуске
    тишина вредна: владелица нажала и ждёт ответа, а получает его только
    в логах Render, куда не ходит.

    Поэтому здесь ошибка возвращается текстом, с файлом и строкой. Имя
    ошибки без места — не отчёт, а намёк: «string index out of range»
    встречается в сотне мест.
    """
    try:
        return await publish_slot(bot, force=want) if want \
            else await publish_slot(bot)
    except Exception as e:
        import traceback
        frames = traceback.extract_tb(e.__traceback__)
        where = " ← ".join(
            f"{f.filename.rsplit('/', 1)[-1]}:{f.lineno}" for f in frames[-3:])
        logging.exception(f"Ручной выпуск слота упал: {e}")
        await database.set_setting(
            "digest_last_error",
            f"ручной выпуск {want or ''}: {type(e).__name__}: "
            f"{str(e)[:120]} ({where})")
        return (f"❌ {type(e).__name__}: {html.escape(str(e)[:160])}\n\n"
                f"<code>{html.escape(where)}</code>")


async def refresh_bot_name(bot: Bot) -> bool:
    """Сверить имя бота с тем, что знает Telegram.

    Имя меняют в BotFather, а бот узнаёт об этом только при запуске. Пока
    он держит старое, кнопки-ссылки в новых постах ведут в никуда — и
    заметно это не сразу. Раз в сутки спросить дешевле, чем объяснять.
    """
    try:
        me = await bot.get_me()
    except Exception as e:
        logging.warning(f"Имя бота не проверилось: {e}")
        return False
    if not me.username:
        return False
    if await database.get_setting(BOT_KEY) == me.username:
        return False
    await database.set_setting(BOT_KEY, me.username)
    logging.info(f"Имя бота изменилось: теперь @{me.username}")
    return True


async def scheduler(bot: Bot):
    """Ведёт день по сетке. Просыпается часто и коротко: слот в 08:00
    должен выйти в восемь, а не когда придёт черёд двенадцатичасового
    круга."""
    await asyncio.sleep(60)
    ticks = 0
    while True:
        try:
            # 288 кругов по пять минут — сутки.
            if ticks % 288 == 0:
                await refresh_bot_name(bot)
            ticks += 1
            result = await publish_slot(bot)
            if result != "не время":
                logging.info(f"Дайджест: {result}")
        except Exception as e:
            # Ошибка планировщика оседала в логе Render, а туда владелец не
            # смотрит: канал молчал, и причина молчания была не видна нигде.
            logging.exception(f"Ошибка планировщика дайджеста: {e}")
            try:
                # Имя ошибки без места — не отчёт, а намёк: «string index
                # out of range» встречается в сотне мест, и искать по нему
                # можно неделю. Берём последний кадр трассировки — тот, где
                # упало на самом деле.
                import traceback
                last = traceback.extract_tb(e.__traceback__)[-1]
                where = f"{last.filename.rsplit('/', 1)[-1]}:{last.lineno}"
                await database.set_setting(
                    "digest_last_error",
                    f"планировщик: {type(e).__name__}: {str(e)[:120]} "
                    f"({where})")
            except Exception:
                pass
        await asyncio.sleep(300)


# =====================================================================
# УПРАВЛЕНИЕ (только владелец)
# =====================================================================

@router.callback_query(F.data.startswith("vote_"))
async def take_vote(call: CallbackQuery):
    """Отклик читателя прямо под постом канала"""
    try:
        _, section, raw = call.data.split("_", 2)
        item_id = int(raw)
    except (ValueError, IndexError):
        await call.answer()
        return

    added, total = await database.toggle_vote(section, item_id, call.from_user.id)
    label = VOTE_LABELS.get(section, "Отклик")
    try:
        await call.message.edit_reply_markup(
            reply_markup=_with_vote(call.message.reply_markup, section, item_id,
                                    f"{label} · {total}" if total else label))
    except Exception:
        pass          # разметка могла не измениться — это не ошибка
    await call.answer("Отмечено" if added else "Отметка снята")


def _with_vote(markup, section: str, item_id: int, text: str):
    """Перерисовывает только кнопку отклика, не трогая остальные"""
    rows = []
    for row in (markup.inline_keyboard if markup else []):
        rows.append([
            InlineKeyboardButton(text=text, callback_data=b.callback_data)
            if b.callback_data == f"vote_{section}_{item_id}" else b
            for b in row])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(F.text.startswith("/plan"))
async def plan_command(message: Message):
    """Что выйдет в ближайшие дни — заранее, чтобы успеть поправить.

    План считается тем же правилом, что и публикация: первый годный из
    очереди. Уже выбранное помечается по ходу, иначе один и тот же
    материал показался бы во всех днях сразу.
    """
    if not config.is_admin(message.from_user.id):
        return

    parts = message.text.split()
    try:
        days = max(1, min(5, int(parts[1]))) if len(parts) > 1 else 1
    except ValueError:
        days = 1

    now = await _local_now()
    taken = set()
    lines = [f"🗓 <b>План на {'завтра' if days == 1 else f'{days} дн.'}</b>"]

    for day in range(1, days + 1):
        that_day = now + timedelta(days=day)
        date = that_day.strftime("%d.%m")
        lines.append(f"\n<b>{date}</b>")
        for at, slot, _ in SCHEDULE:
            hh, mm = _slot_at(at, slot, that_day)
            at = f"{hh:02d}:{mm:02d}"
            if slot == "morning":
                lines.append(f"{at} — новости и курсы <i>(соберутся утром)</i>")
                continue
            if slot == "tennis":
                lines.append(f"{at} — расписание матчей <i>(по факту дня)</i>")
                continue
            if slot == "results":
                lines.append(f"{at} — итоги вчерашнего дня <i>(по факту)</i>")
                continue
            if slot == "puzzle":
                bank = await database.count_puzzles()
                used = len(await database.published_puzzle_ids())
                left = max(0, bank - used)
                lines.append(f"{at} — задача дня "
                             f"<i>(в банке {bank}, не выходило {left})</i>")
                continue

            if slot == "sport":
                try:
                    n = int(await database.get_setting("digest_sport_n") or 0)
                except (TypeError, ValueError):
                    n = 0
                fact = _sport_fact(n + day - 1)
                lines.append(f"{at} — {html.escape(fact[:60])}…")
                continue

            section = SLOT_SECTION.get(slot)
            if not section:
                continue
            picked = None
            for candidate in await database.next_candidates(section, limit=40):
                if (section, candidate) in taken:
                    continue
                built = await _build(section, candidate)
                if not built or readiness(section, built):
                    continue
                taken.add((section, candidate))
                picked = (built[0] or "")[:52]
                break
            title = SECTION_TITLES.get(section, section)
            lines.append(f"{at} — {title}: "
                         + (html.escape(picked) if picked
                            else "<i>нечего — пойдёт напоминанием</i>"))

    lines.append("\n<i>Поправить текст или приложить фото — и план пересчитается сам.</i>")
    lines.append("<code>/plan 3</code> — на три дня вперёд")
    await message.answer("\n".join(lines))


@router.message(F.text.startswith("/buffer"))
async def buffer_command(message: Message):
    """Что сейчас нельзя опубликовать и почему.

    Не хранимый список, а ответ на вопрос в момент вопроса: причина
    вычисляется по самому материалу, поэтому буфер не может разойтись
    с действительностью.
    """
    if not config.is_admin(message.from_user.id):
        return

    parts = message.text.split(maxsplit=1)
    only = parts[1].strip().lower() if len(parts) > 1 else ""
    only = SECTION_ALIASES.get(only, only)

    sections = [only] if only in SECTION_TITLES else list(SECTION_TITLES)
    lines, total = [], 0

    for section in sections:
        stuck = []
        for candidate in await database.next_candidates(section, limit=60):
            built = await _build(section, candidate)
            if not built:
                continue
            why = readiness(section, built)
            if why:
                stuck.append((candidate, (built[0] or "")[:44], why))
        total += len(stuck)
        if not stuck:
            continue
        lines.append(f"\n<b>{SECTION_TITLES.get(section, section)}</b> — {len(stuck)}")
        for _, title, why in stuck[:12]:
            lines.append(f"• {html.escape(title)}\n  <i>{html.escape(why)}</i>")
        if len(stuck) > 12:
            lines.append(f"  …и ещё {len(stuck) - 12}")

    if not total:
        await message.answer("🗂 <b>Буфер пуст</b>\n\nВсё готово к публикации.")
        return

    await message.answer(
        f"🗂 <b>Буфер</b> — ждёт правки: {total}\n" + "\n".join(lines)
        + "\n\n<i>Исправьте причину — материал опубликуется сам, "
          "ничего нажимать не нужно.</i>\n\n"
          "<code>/buffer путешествия</code> — только один раздел")


# В группе Telegram дописывает к команде имя бота: приходит не «/id»,
# а «/id@имя_бота». Точное сравнение этого не ловило — и команда,
# существующая ровно для групп, в группе и не работала.
@router.message(F.text.regexp(r"^/id(@\w+)?\s*$"))
async def show_chat_id(message: Message):
    """Спрашивает прямо здесь: какой раздел дублировать в эту тему.

    Раньше команда отдавала готовую строку, которую надо было скопировать
    и переслать боту в личку. Копирование между чатами — ровно тот шаг,
    на котором работа и останавливается, поэтому теперь достаточно нажать.
    """
    if not config.is_admin(message.from_user.id):
        return

    chat_id, thread = message.chat.id, message.message_thread_id
    rows = [[InlineKeyboardButton(
        text=title, callback_data=f"setmirror_{section}_{chat_id}_{thread or 0}")]
        for section, title in (("morning", "📰 Сюда — новости и курсы"),
                               ("genetics", "🧬 Сюда — генетику"),
                               ("recipes", "🍳 Сюда — кулинарию"),
                               ("travel", "🌍 Сюда — путешествия"),
                               ("books", "📚 Сюда — книги"),
                               ("art", "🖼 Сюда — картины"),
                               ("sport", "🏅 Сюда — спортивные факты"))]
    rows.append([InlineKeyboardButton(
        text="📥 Сюда — вообще всё", callback_data=f"setmirror_all_{chat_id}_{thread or 0}")])
    # Отдельной строкой и без дублирования постов: аватарка группе нужна
    # чаще, чем пересылка, а искать её номер отдельной командой — работа
    # на пустом месте.
    rows.append([InlineKeyboardButton(
        text="🖼 Поставить сюда аватарку клуба",
        callback_data=f"clubpic_{chat_id}")])

    where = f"Чат <code>{chat_id}</code>" + (f", тема <code>{thread}</code>" if thread else "")
    text = (f"📍 {where}\n\nЧто дублировать сюда из канала?")
    kb = InlineKeyboardMarkup(inline_keyboard=rows)

    # Ответ уходит в личку, а не в тему, где набрали команду. Список
    # разделов с номерами чатов — служебное: показать его в группе
    # значит показать всем, кто туда зашёл. А номер темы без ответа в
    # ней же узнать нельзя — отсюда и такая развилка.
    if message.chat.type != "private":
        try:
            await message.bot.send_message(message.from_user.id, text,
                                           reply_markup=kb)
        except Exception as e:
            logging.warning(f"Ответ на /id не ушёл в личку: {e}")
            # Личка закрыта — тогда уж в группе, иначе человек остаётся
            # ни с чем и не понимает, почему.
            await message.answer(text, reply_markup=kb)
        return

    await message.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("setmirror_"))
async def set_mirror_here(call: CallbackQuery):
    if not config.is_admin(call.from_user.id):
        await call.answer()
        return
    try:
        _, section, chat_id, thread = call.data.split("_", 3)
    except ValueError:
        await call.answer()
        return

    await database.set_setting(MIRROR_KEY, chat_id)
    await database.set_setting("digest_club_username", "")
    if section == "all":
        await database.set_setting(MIRROR_THREAD_KEY, thread if thread != "0" else "")
        label = "всё"
    else:
        await database.set_setting(f"{MIRROR_THREAD_KEY}_{section}",
                                   thread if thread != "0" else "")
        label = SECTION_TITLES.get(section, section)

    await call.message.edit_text(
        f"✅ {label} будет дублироваться сюда.\n\n"
        "Для остальных разделов напишите <code>/id</code> в их темах.")
    await call.answer("Готово")


@router.message(F.text.regexp(r"^/дослать|^/remirror"))
async def remirror(message: Message, bot: Bot):
    """Дослать в группу пост, который там не появился.

    Дубль делается в момент публикации, и пост, вышедший до того, как
    тема была задана, задним числом туда не попадёт. Переиздавать его
    ради этого — значит получить вторую копию в канале: читатель
    увидит одно и то же дважды, а виновата настройка, о которой он не
    знает.

    Поэтому отдельная команда. Нужна она не только сейчас: дубль
    падает и от закрытой темы, и от снятых прав, и после починки
    вышедшее всё равно остаётся недосланным.
    """
    if not config.is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) < 3 or not parts[1].isdigit():
        await message.answer(
            "📤 <b>Дослать пост в группу</b>\n\n"
            "<code>/дослать 412 картины</code>\n\n"
            "Первое — номер поста в канале: откройте пост, "
            "«Копировать ссылку», последнее число в ней.\n"
            "Второе — раздел: "
            + ", ".join(sorted(set(SECTION_ALIASES) - set(SECTION_ALIASES.values())))
            + ".")
        return

    section = SECTION_ALIASES.get(" ".join(parts[2:]).lower())
    if not section:
        await message.answer("Такого раздела нет. Возможные: "
                             + ", ".join(sorted(set(SECTION_ALIASES)
                                                - set(SECTION_ALIASES.values()))))
        return

    chat, _ = await _target()
    if not chat:
        await message.answer("Канал не задан: <code>/digest chat -100…</code>")
        return

    thread = await _mirror_thread(section)
    failed = await _mirror(bot, chat, int(parts[1]), section, complain=False)
    if failed:
        await message.answer(
            f"⚠️ Пост {parts[1]} в группу не ушёл.\n\n"
            f"{_mirror_reason(failed, thread)}\n\n"
            f"<code>{html.escape(failed[:200])}</code>")
        return
    await message.answer(
        f"📤 Отправила пост {parts[1]} в "
        f"{_section_title(section)} → "
        f"тема {thread or 'общий поток'}.")


@router.callback_query(F.data.startswith("mirroragain_"))
async def mirror_again(call: CallbackQuery, bot: Bot):
    """Дослать тот же пост после починки — кнопкой, без поиска номера"""
    if not config.is_admin(call.from_user.id):
        await call.answer()
        return
    try:
        _, section, message_id = call.data.split("_", 2)
        message_id = int(message_id)
    except ValueError:
        await call.answer()
        return

    chat, _ = await _target()
    if not chat:
        await call.answer("Канал не задан", show_alert=True)
        return

    thread = await _mirror_thread(section)
    failed = await _mirror(bot, chat, message_id, section, complain=False)
    if failed:
        await call.message.answer(
            f"⚠️ Всё ещё не уходит.\n\n{_mirror_reason(failed, thread)}\n\n"
            f"<code>{html.escape(failed[:200])}</code>")
        await call.answer("Не прошло")
        return

    await call.message.edit_text(
        f"✅ Пост дошёл до группы: {_section_title(section)} → "
        f"тема {thread or 'общий поток'}.")
    await call.answer("Готово")


@router.callback_query(F.data.startswith("mirrornew_"))
async def mirror_new_topic(call: CallbackQuery, bot: Bot):
    """Завести тему в группе и дослать в неё пост.

    Закрытый общий поток — тупик: тему в нём не задать командой
    «/id», потому что писать туда нельзя вообще. Руками это пять
    шагов в настройках группы, и каждый следующий пост до тех пор
    теряет копию. Боту, если он администратор с правом на темы,
    хватает одного вызова.

    Тема одна на все разделы: канал не должен расползаться по группе
    десятком веток. У кого раздел уже привязан к своей теме, тот
    этого даже не заметит — своя настройка перевешивает общую.
    """
    if not config.is_admin(call.from_user.id):
        await call.answer()
        return
    try:
        _, section, message_id = call.data.split("_", 2)
        message_id = int(message_id)
    except ValueError:
        await call.answer()
        return

    target = await database.get_setting(MIRROR_KEY)
    chat, _ = await _target()
    if not target or not chat:
        await call.answer("Группа или канал не заданы", show_alert=True)
        return

    try:
        topic = await bot.create_forum_topic(chat_id=int(target),
                                             name=FORUM_TOPIC_NAME)
    except Exception as e:
        await call.message.answer(
            f"⚠️ Тему завести не вышло.\n\n"
            f"Боту нужно быть администратором группы с правом «Управление "
            f"темами». Либо группа вообще без тем — тогда дело не в теме, "
            f"а в правах на отправку сообщений.\n\n"
            f"<code>{html.escape(str(e)[:200])}</code>")
        await call.answer("Не вышло")
        return

    thread = str(topic.message_thread_id)
    await database.set_setting(MIRROR_THREAD_KEY, thread)

    failed = await _mirror(bot, chat, message_id, section, complain=False)
    if failed:
        await call.message.answer(
            f"📂 Тема «{FORUM_TOPIC_NAME}» создана (<code>{thread}</code>), "
            f"но пост в неё не ушёл.\n\n{_mirror_reason(failed, thread)}\n\n"
            f"<code>{html.escape(failed[:200])}</code>")
        await call.answer("Тема есть, пост нет")
        return

    await call.message.edit_text(
        f"✅ Тема «{FORUM_TOPIC_NAME}» создана, пост в ней.\n\n"
        f"Туда теперь идут все разделы, у которых нет своей темы. "
        f"Поменять — напишите <code>/id</code> в нужной.")
    await call.answer("Готово")


@router.message(F.text.startswith("/digest"))
async def digest_command(message: Message, bot: Bot):
    if not config.is_admin(message.from_user.id):
        return

    parts = message.text.split(maxsplit=2)
    command = parts[1] if len(parts) > 1 else "status"

    if command == "now":
        await message.answer(f"📤 {await publish_next(bot)}")
        return

    if command == "reset":
        # Подтверждение обязательно: восстановить историю публикаций
        # неоткуда, а без неё канал выложит всё заново с начала.
        confirm = parts[2].strip().lower() if len(parts) > 2 else ""
        with_channels = "всё" in confirm or "все" in confirm

        if confirm not in ("да", "да всё", "да все", "всё", "все"):
            stats = await database.digest_stats()
            published = sum(v["published"] for v in stats.values())
            await message.answer(
                f"🧹 <b>Сброс истории публикаций</b>\n\n"
                f"Забудется: {published} публикаций и отметки сегодняшних слотов.\n"
                f"Материал останется весь — канал просто начнёт заново.\n\n"
                "<code>/digest reset да</code> — сбросить\n"
                "<code>/digest reset да всё</code> — плюс забыть номера постов "
                "в справочниках (только если вы вычистили и их каналы)")
            return

        result = await database.reset_digest(with_channels)
        body = "\n".join(f"{k}: {v}" for k, v in result.items())
        await message.answer(
            f"🧹 <b>Сброшено</b>\n\n{body}\n\n"
            "Канал начнёт с начала по расписанию. "
            "Проверить, что готово к выходу: <code>/buffer</code>")
        return

    if command == "slot":
        # С именем — выпустить именно этот слот, не дожидаясь его часа.
        # Без имени — то, чьё время уже пришло.
        want = parts[2].strip().lower() if len(parts) > 2 else ""
        if want:
            known = {s for _, s, _ in SCHEDULE}
            if want not in known:
                await message.answer("Слоты: " + ", ".join(sorted(known)))
                return
            await message.answer(f"📤 {await _try_slot(bot, want)}")
            return
        await message.answer(f"📤 {await _try_slot(bot)}")
        return

    if command in ("пауза", "пуск"):
        # «/digest пауза генетика путешествия» — на время турнира.
        # Имена те же, что у слотов, плюс русские: вводить latin-слово
        # «genetics» в разговоре про генетику противоестественно.
        want = (parts[2] if len(parts) > 2 else "").lower().split()
        names = {**{s: s for _, s, _ in SCHEDULE},
                 "генетика": "genetics", "путешествия": "travel",
                 "утро": "morning", "книги": "books", "задача": "puzzle",
                 "картина": "art", "спорт": "sport", "ужин": "dinner",
                 "теннис": "tennis", "итоги": "results"}
        picked = {names[w] for w in want if w in names}
        unknown = [w for w in want if w not in names]
        if not picked:
            await message.answer(
                "Формат: <code>/digest пауза генетика путешествия</code>\n"
                "Разделы: " + ", ".join(sorted(k for k in names if k.isalpha()
                                               and not k.isascii())))
            return
        now_off = await paused_slots()
        now_off = (now_off | picked) if command == "пауза" else (now_off - picked)
        await set_paused(now_off)
        titles = ", ".join(SLOT_TITLES.get(s, s) for s in sorted(picked))
        tail = f"\n\nНе знаю таких: {html.escape(', '.join(unknown))}" if unknown else ""
        if command == "пауза":
            await message.answer(
                f"⏸ По расписанию не выходит: {titles}\n\n"
                "Кнопкой «Опубликовать сейчас» выпустится всё равно — "
                "пауза про сетку, а не про запрет.\n"
                f"Вернуть: <code>/digest пуск {' '.join(want)}</code>{tail}")
        else:
            await message.answer(f"▶️ Снова по расписанию: {titles}{tail}")
        return

    if command == "tz" and len(parts) > 2:
        await database.set_setting(TZ_KEY, parts[2].strip())
        now = await _local_now()
        await message.answer(f"✅ Часовой пояс UTC{parts[2].strip():+}\n"
                             f"Сейчас у читателя: {now:%H:%M}")
        return

    if command == "ref" and len(parts) > 2:
        # «/digest ref travel https://t.me/…» — справочник для раздела
        bits = parts[2].split()
        key = REF_CHANNELS.get(bits[0].lower() if bits else "")
        if not key or len(bits) < 2:
            await message.answer("Формат: <code>/digest ref travel https://t.me/имя</code>\n"
                                 "Разделы: " + ", ".join(REF_CHANNELS))
            return
        await database.set_setting(key[0], bits[1])
        await message.answer(f"✅ {key[1]} → {html.escape(bits[1])}")
        return

    if command == "shop":
        sections = [s for _, s, _ in SCHEDULE]
        # /digest shop — показать, что уже настроено
        if len(parts) < 3:
            lines = ["🛒 <b>Офферы разделов</b>", ""]
            for section in sections:
                label, template = await _shop_template(section)
                mark = f"{label or _shop_label(template)}" if template else "—"
                lines.append(f"{SLOT_TITLES.get(section, section)}: {mark}")
            lines += ["", "Задать: <code>/digest shop travel ✈️ Отели | https://…{q}…</code>",
                      "Снять: <code>/digest shop travel нет</code>",
                      "<code>{q}</code> — запрос, <code>{sub}</code> — метка раздела "
                      "для статистики сети."]
            await message.answer("\n".join(lines))
            return

        # Раздел указан первым словом; без него — книги, как было раньше
        head = parts[2].split(maxsplit=1)
        if head[0].lower() in sections:
            section, value = head[0].lower(), (head[1].strip() if len(head) > 1 else "")
        else:
            section, value = "books", parts[2].strip()

        if value.lower() in ("нет", "off", ""):
            await database.set_setting(SHOP_SECTION_KEY + section, "")
            if section == "books":
                await database.set_setting(SHOP_KEY, "")
            await message.answer(f"✅ Оффер снят: {SLOT_TITLES.get(section, section)}")
            return

        url_part = value.split("|", 1)[1].strip() if "|" in value else value
        if not url_part.startswith("http"):
            await message.answer(
                "Нужна ссылка, начиная с https://\n\n"
                "Можно с подписью: <code>Подпись | https://…</code>")
            return

        await database.set_setting(SHOP_SECTION_KEY + section, value)
        shops = await _shop_templates(section)
        lines = [f"✅ {SLOT_TITLES.get(section, section)}: магазинов {len(shops)}", ""]

        # Проверяем ссылку, а не предлагаем проверить. «Посмотрите, что
        # открывается» — работа, которую владелица не сделает, а
        # неработающая партнёрская ссылка сама о себе не скажет: кнопка
        # есть, нажатия идут, заказов нет.
        for label, template in shops:
            sample = _shop_url(template,
                               "Энди Гроув — Высокоэффективный менеджмент",
                               section)
            name = label or _shop_label(sample)
            lines.append(f"<b>{html.escape(name)}</b>")
            where, why = await _check_url(sample)
            if where:
                lines.append(f"ведёт на <code>{html.escape(where)}</code>")
            else:
                lines.append(f"⚠️ {html.escape(why)}")
            lines.append(f"<code>{html.escape(sample[:200])}</code>")
            lines.append("")

        lines.append("<i>Несколько магазинов — каждый своей строкой "
                     "в одном сообщении.</i>")
        await message.answer("\n".join(lines))
        return

    if command == "note" and len(parts) > 2:
        body = parts[2].strip()
        head = body.split(maxsplit=1)
        known = {k for k, _ in SHOP_LABELS}
        if head and head[0].lower() in known:
            shop, value = head[0].lower(), (head[1].strip() if len(head) > 1 else "")
            key = SHOP_NOTE_KEY + shop
        else:
            shop, value, key = None, body, DISCLOSURE_KEY
        if value.lower() in ("нет", "off"):
            value = ""
        await database.set_setting(key, value)
        where = f" для {shop}" if shop else " общая"
        await message.answer(
            f"✅ Пометка{where}: {html.escape(value) or 'снята'}\n\n"
            "Своя пометка магазину:\n"
            "<code>/digest note litres РЕКЛАМА. ООО «ЛитРес». "
            "ИНН 7719571260</code>\n\n"
            "Токен <code>ERID</code> дописывать не нужно — бот возьмёт его "
            "из самой ссылки и добавит в конец.")
        return

    if command == "сводка" or command == "summary":
        if len(parts) > 2 and parts[2].strip().lower() in ("заново", "reset"):
            await database.set_setting(SUMMARY_KEY, "")
            await message.answer("✅ Сводку соберу заново при следующем показе.")
            return
        headlines = await _news_text(await _news_country())
        if not headlines:
            await message.answer("Заголовков пока нет — сборщик обновляет "
                                 "ленту раз в сутки.")
            return
        summary = await _news_summary(headlines)
        await message.answer(
            (f"📝 <b>Сводка на сегодня</b>\n\n{html.escape(summary)}"
             if summary else
             "Сводка не собралась — вероятно, не задан ключ Anthropic "
             "или кончились средства на счёте. Заголовки выйдут без неё.")
            + "\n\nСобрать заново: <code>/digest сводка заново</code>")
        return

    if command in ("генетика", "genetics"):
        if len(parts) > 2 and parts[2].strip().lower() in ("заново", "reset"):
            await database.set_setting(GEN_SUMMARY_KEY, "")
            await message.answer("✅ Обзор генетики соберу заново.")
            return
        headlines = await _genetics_text()
        if not headlines:
            await message.answer("Заголовков по генетике пока нет — "
                                 "сборщик обновляет ленты раз в сутки.")
            return
        summary = await _summary(headlines, GEN_PROMPT, GEN_SUMMARY_KEY,
                                 "генетика")
        if not summary:
            await message.answer(
                "Обзор не собрался — вероятно, нет ключа Anthropic. Без него "
                "блок в канал не выйдет: одни английские заголовки читать "
                "никто не станет.\n\n"
                "Собрать заново: <code>/digest генетика заново</code>")
            return
        # Показываем ровно то, что уйдёт в канал, вместе с источниками:
        # сводку без ссылок нечем проверить.
        await message.answer(
            f"🧬 <b>Обзор генетики</b>\n\n{html.escape(summary)}\n\n"
            f"<b>Источники:</b>\n{_sources_html(headlines)}\n\n"
            f"Собрать заново: <code>/digest генетика заново</code>",
            disable_web_page_preview=True)
        return

    if command == "motto":
        now = await _local_now()
        if len(parts) > 2:
            off = parts[2].strip().lower() in ("нет", "off", "выкл")
            await database.set_setting(MOTTO_KEY, "нет" if off else "")
            await message.answer("✅ Фраза дня убрана из утреннего выпуска."
                                 if off else
                                 f"✅ Фраза дня вернулась. Сегодня: _{_motto(now)}_"
                                 .replace("_", ""))
            return
        state = "выключена" if (await database.get_setting(MOTTO_KEY)) == "нет" else "включена"
        await message.answer(
            f"💬 <b>Фраза дня</b> — {state}\n\n"
            f"Сегодня: <i>{html.escape(_motto(now))}</i>\n\n"
            f"Запас: {len(MOTTOS)} на будни, {len(MOTTOS_WEEKEND)} на выходные. "
            f"Меняется раз в сутки.\n"
            f"Убрать: <code>/digest motto нет</code>")
        return

    if command == "club" and len(parts) > 2:
        value = "" if parts[2].strip().lower() in ("нет", "off") else parts[2].strip()
        await database.set_setting(CLUB_LINK_KEY, value)
        await message.answer(
            f"✅ Приглашение в клуб: {html.escape(value)}" if value
            else "✅ Приглашение снято — кнопка поведёт прямо в тему группы.")
        return

    # Куда ведёт кнопка после расшифровки. Пока ссылки нет, кнопки
    # тоже нет: «мини-курс», который никуда не ведёт, хуже её
    # отсутствия.
    if command in ("курс", "course"):
        if len(parts) > 2:
            value = "" if parts[2].strip().lower() in ("нет", "off") \
                else parts[2].strip()
            await database.set_setting("decode_course", value)
            await message.answer(
                f"✅ Мини-курс: {html.escape(value)}\n\nКнопка появится "
                f"под ответом расшифровки."
                if value else "✅ Кнопка мини-курса убрана.")
            return
        now_url = await database.get_setting("decode_course") \
            or await database.get_setting("ref_genetics")
        await message.answer(
            f"🎓 <b>Мини-курс по генетике</b>\n\n"
            + (f"Сейчас: {html.escape(now_url)}" if now_url
               else "Ссылка не задана — кнопки под расшифровкой нет.")
            + "\n\nЗадать: <code>/digest курс https://t.me/…</code>")
        return

    if command == "bot" and len(parts) > 2:
        await database.set_setting(BOT_KEY, parts[2].strip().lstrip("@"))
        await message.answer(
            f"✅ Бот для ссылок: @{html.escape(parts[2].strip().lstrip('@'))}\n\n"
            "Теперь под постами появятся кнопки заказа.")
        return

    if command == "country" and len(parts) > 2:
        raw = parts[2].strip().lower()
        code = NEWS_ALIASES.get(raw)
        if not code:
            await message.answer("Возможные страны: "
                                 + ", ".join(NEWS_COUNTRIES.values()))
            return
        await database.set_setting(NEWS_COUNTRY_KEY, code)
        has = bool(await _news_text(code))
        await message.answer(
            f"✅ Новости берём для: {NEWS_COUNTRIES[code]}\n"
            + ("Лента загружена." if has
               else "⚠️ Лента пока пуста — сборщик обновляет её раз в сутки."))
        return

    if command == "chat" and len(parts) > 2:
        await database.set_setting("digest_channel_username", "")
        await database.set_setting(TARGET_KEY, parts[2].strip())
        await message.answer(f"✅ Канал публикации: <code>{html.escape(parts[2].strip())}</code>")
        return

    if command == "mirror" and len(parts) > 2:
        # «id_группы [номер_темы] [раздел]». Без раздела тема считается общей,
        # без темы — дубль идёт в общий поток группы.
        bits = parts[2].split()
        thread = bits[1] if len(bits) > 1 else ""
        if thread and not thread.isdigit():
            # Раньше сюда попадало слово из примера — и дубль молча не шёл.
            await message.answer(
                f"❌ «{html.escape(thread)}» — не номер темы.\n\n"
                "Проще всего: напишите <code>/id</code> прямо в нужной теме "
                "группы и нажмите кнопку — номер подставится сам.")
            return
        await database.set_setting(MIRROR_KEY, bits[0])
        await database.set_setting("digest_club_username", "")

        if len(bits) > 2:
            # Всё после номера темы — название раздела: у тем бывают имена
            # из нескольких слов, и обрывать их на первом было бы обидно.
            section = SECTION_ALIASES.get(" ".join(bits[2:]).lower())
            if not section:
                await message.answer(
                    "❌ Неизвестный раздел. Возможные: "
                    + ", ".join(sorted(set(SECTION_ALIASES) - set(SECTION_ALIASES.values())))
                )
                return
            await database.set_setting(f"{MIRROR_THREAD_KEY}_{section}", thread)
            await message.answer(
                f"✅ {SECTION_TITLES[section]} → группа "
                f"<code>{html.escape(bits[0])}</code>, тема {html.escape(thread) or 'общая'}"
            )
            return

        await database.set_setting(MIRROR_THREAD_KEY, thread)
        await message.answer(
            f"✅ Дубль в группу: <code>{html.escape(bits[0])}</code>"
            + (f" · тема {html.escape(thread)} для всех разделов без своей"
               if thread else " · общий поток")
        )
        return

    if command == "nomirror":
        await database.set_setting(MIRROR_KEY, "")
        # Чистим все разделы, у которых бывает своя тема, а не только
        # те, что крутятся в ротации справочников. Иначе «темы забыты»
        # — неправда: книги и картины в ротации не участвуют, и их
        # темы пережили бы отключение, чтобы всплыть при следующем
        # включении уже неверными.
        for section in set(SECTION_TITLES) | set(SECTION_ALIASES.values()):
            await database.set_setting(f"{MIRROR_THREAD_KEY}_{section}", "")
        await database.set_setting(MIRROR_THREAD_KEY, "")
        await message.answer("✅ Дубль в группу отключён, темы забыты.")
        return

    if command == "ad" and len(parts) > 2:
        await database.set_setting("digest_ad", parts[2])
        await message.answer("✅ Рекламный блок сохранён — пойдёт в следующие посты.")
        return

    if command == "noad":
        await database.set_setting("digest_ad", "")
        await message.answer("✅ Рекламный блок снят.")
        return

    chat, thread = await _target()
    stats = await database.digest_stats()
    now = await _local_now()
    raw_country = await database.get_setting(NEWS_COUNTRY_KEY) or NEWS_COUNTRY_DEFAULT
    code = NEWS_ALIASES.get(raw_country.strip().lower(), raw_country)
    country = NEWS_COUNTRIES.get(code, code)
    if not await _news_text(code):
        country += " ⚠️ лента пуста"
    target_name = await _chat_name(bot, chat) if chat else ""
    bot_name = (await database.get_setting(BOT_KEY) or "").lstrip("@")
    lines = [
        "📤 <b>Дайджест-канал</b>",
        f"Цель: {html.escape(target_name) if target_name else ''} "
        f"<code>{chat or 'не задана'}</code>"
        + (f" · тема {thread}" if thread else ""),
        f"Время у читателя: {now:%H:%M}, новости для: {html.escape(country)}",
        # Имя бота — основа всех ссылок из канала: по ним читатель, который
        # бота никогда не открывал, попадает внутрь одним нажатием.
        ("Ссылки из канала ведут на: @" + html.escape(bot_name)) if bot_name
        else "⚠️ Имя бота неизвестно — кнопки «напомнить» и «заказать» "
             "покажут текст вместо перехода в бота. Обычно чинится "
             "перезапуском сервиса.",
        "",
        "<b>Сетка дня</b>",
    ]
    today = now.strftime("%Y-%m-%d")
    for at, slot, _ in schedule_now():
        done = await database.get_setting(f"digest_slot_{slot}") == today
        # Названия слотов живут в SLOT_TITLES; свой список здесь был
        # копией, и новый слот в нём не появлялся — в сетке дня светилось
        # служебное слово «art» вместо «Картина дня».
        titles = {slot: name.split(" ", 1)[-1].lower()
                  for slot, name in SLOT_TITLES.items()}
        lines.append(f"{'✅' if done else '⬜️'} {at} — {titles.get(slot, slot)}")
    lines.append("")
    for section, data in stats.items():
        lines.append(f"{SECTION_TITLES.get(section, section)}: "
                     f"{data['published']} из {data['total']}, "
                     f"{_stock_left(data['published'], data['total'])}")

    # Задачи считаются иначе: у них свой журнал выпусков, и в общий
    # список разделов они не укладываются. А видеть их надо — отказ
    # выпуска был невидим, и «головоломки перестали выходить»
    # приходилось замечать на глаз.
    try:
        import puzzle_daily
        lines.append(puzzle_daily.health_line(await puzzle_daily.health()))
    except Exception as e:
        logging.warning(f"Состояние банка задач не прочиталось: {e}")

    mirror = await database.get_setting(MIRROR_KEY)
    mirror_name = await _chat_name(bot, mirror) if mirror else ""
    lines.append(f"\nДубль в группу: {html.escape(mirror_name)} "
                 f"<code>{mirror or 'нет'}</code>")
    if mirror:
        shown = list(SECTION_TITLES) + ["morning", "sport"]
        for section in shown:
            thread = await _mirror_thread(section)
            if thread and not str(thread).isdigit():
                where = f"⚠️ испорчен номер темы «{html.escape(str(thread))}»"
            elif thread:
                where = f"тема {thread}"
            else:
                where = "общий поток"
            names = dict(SECTION_TITLES, morning="📰 Новости и курсы",
                         sport="🏅 Спортивные факты")
            lines.append(f"  {names.get(section, section)} → {where}")

    ad = await database.get_setting("digest_ad")
    lines.append(f"Реклама: {'есть' if ad else 'нет'}")

    # Что вышло сегодня, а что молчит.
    #
    # Раньше о пропущенном выпуске узнавали, листая канал: пост не
    # вышел, а причина лежала в логах Render, куда никто не смотрит.
    # Вопрос «почему вчера не было картины» должен иметь ответ здесь.
    now = await _local_now()
    today = now.strftime("%Y-%m-%d")
    off = await paused_slots()
    done, waiting, ahead, holds = [], [], [], []
    for at, slot, _ in schedule_now():
        name = SLOT_TITLES.get(slot, slot)
        # Поставленный на паузу раздел нельзя считать пропавшим: иначе
        # экран каждый день кричит о сбое, которого нет, и перестаёт
        # значить что-либо вообще.
        if slot in off:
            holds.append(name)
        elif await database.get_setting(f"digest_slot_{slot}") == today:
            done.append(name)
        elif (now.hour, now.minute) >= tuple(int(x) for x in at.split(":")):
            waiting.append(f"{at} {name}")
        else:
            ahead.append(f"{at} {name}")

    lines.append(f"\n<b>Сегодня, {now.strftime('%d.%m %H:%M')}</b>")
    lines.append(f"Вышло: {len(done)} из {len(SCHEDULE) - len(holds)}")
    if holds:
        lines.append("⏸ <b>На паузе:</b> "
                     + ", ".join(html.escape(x) for x in holds))
    if waiting:
        # Главное в этом экране: слот, чьё время прошло, а поста нет.
        lines.append("⚠️ <b>Время прошло, а выпуска нет:</b>\n  "
                     + "\n  ".join(html.escape(x) for x in waiting))
    if ahead:
        lines.append(f"Впереди: {html.escape(ahead[0])}"
                     + (f" и ещё {len(ahead) - 1}" if len(ahead) > 1 else ""))

    error = await database.get_setting("digest_last_error")
    if error:
        lines.append(f"\n⚠️ Последний сбой: <code>{html.escape(error)}</code>")
    lines.append("\n<code>/digest пауза генетика путешествия</code> — убрать из сетки\n"
                 "<code>/digest пуск генетика</code> — вернуть\n"
                 "<code>/digest slot</code> — выпустить то, что по времени\n"
                 "<code>/digest tz 3</code> — часовой пояс читателя\n"
                 "<code>/digest country Россия</code> — чьи новости утром\n"
                 "<code>/digest генетика</code> — обзор генетики\n"
                 "<code>/digest ref travel https://t.me/…</code> — справочник раздела\n"
                 "<code>/digest bot имя_бота</code> — куда ведут кнопки заказа\n"
                 "<code>/digest club ссылка</code> — приглашение в группу под постами\n"
                 "<code>/digest motto</code> — фраза дня в утреннем выпуске\n"
                 "<code>/digest курс ссылка</code> — мини-курс под расшифровкой\n"
                 "<code>/digest сводка</code> — что бот скажет о новостях\n"
                 "<code>/digest shop https://…{q}…</code> — партнёрская ссылка на книги\n"
                 "<code>/digest note текст</code> — пометка о партнёрской ссылке\n"
                 "<code>/digest now</code> — опубликовать вне сетки\n"
                 "<code>/digest chat -100…</code> — задать канал\n"
                 "<code>/digest mirror -100… тема раздел</code> — дубль в группу\n"
                 "<code>/digest nomirror</code> — не дублировать\n"
                 "<code>/digest ad текст</code> — рекламный блок\n"
                 "<code>/digest noad</code> — снять рекламу")
    await message.answer("\n".join(lines))
