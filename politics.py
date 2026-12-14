# politics.py — что сделали лидеры четырёх стран за сутки.
#
# Раздел читают люди, живущие в разных странах: автор в Израиле,
# читатели в России, Франции, США. Каждому важно своё, и собирать это
# в один «мировой обзор» нельзя — выйдет лента чужих заголовков.
# Поэтому четыре блока, по одному на страну.
#
# Сводка пишется по ТЕКСТУ сообщения, а не по заголовку. Заголовок
# почти всегда громче того, что внутри: он продаёт переход, а не
# рассказывает, что случилось. Первая версия раздела выкладывала
# заголовки ссылками — и читатель получал четыре обещания вместо
# четырёх новостей.
#
# Оценок по-прежнему нет. В политике объяснение от имени канала
# читается как позиция, а позиция в канале, где рядом теннис и
# рецепты, стоит половины читателей. Поэтому только факты: кто, что
# сделал, когда.
import asyncio
import html
import logging
import re
from email.utils import parsedate_to_datetime
from datetime import datetime, timedelta, timezone

import database

# Каждую страну читаем в её собственной прессе. Русскоязычный поиск про
# чужого президента приносит не то, что он сделал, а то, что о нём
# сказали у нас: по запросу «президент Франции» выпало «Макрон смешон:
# Филиппо раскрыл, как Путин унизил Макрона». Это комментарий, а не
# новость, и в ленту фактов он не годится.
#
# Ленты самих изданий стоят первыми, ленты Google News — последними.
# Причина не в качестве, а в содержании: у издания в RSS лежит первый
# абзац заметки, у Google News — тот же заголовок второй раз. Сводку по
# второму не напишешь, поэтому Google здесь аварийный источник: лучше
# слабый блок, чем пропавшая страна.
#
# Израиль читаем в израильской прессе — русской и английской сразу.
# Русскоязычные израильские сайты часто закрыты от серверов (403), и
# когда в прошлый раз страна исчезла из поста, причина была именно эта:
# один источник, и тот не ответил.
COUNTRIES = {
    "pol_ru": {
        "flag": "🇷🇺", "ru": "Россия", "lang": "ru",
        "marks": ("путин", "кремл", "президент росс", "правительств",
                  "мишустин", "совбез", "госдум"),
        "feeds": (
            ("Интерфакс", "https://www.interfax.ru/rss.asp"),
            ("Коммерсантъ",
             "https://www.kommersant.ru/RSS/section-politics.xml"),
            ("Google Новости",
             "https://news.google.com/rss/search?q=Путин+президент+России"
             "+when:2d&hl=ru&gl=RU&ceid=RU:ru"),
        )},
    "pol_us": {
        "flag": "🇺🇸", "ru": "США", "lang": "en",
        "marks": ("trump", "president", "white house", "administration",
                  "congress", "senate"),
        "feeds": (
            ("The New York Times",
             "https://rss.nytimes.com/services/xml/rss/nyt/Politics.xml"),
            ("The Guardian",
             "https://www.theguardian.com/us-news/us-politics/rss"),
            ("Google News",
             "https://news.google.com/rss/search?q=President+White+House"
             "+when:2d&hl=en-US&gl=US&ceid=US:en"),
        )},
    "pol_fr": {
        "flag": "🇫🇷", "ru": "Франция", "lang": "fr",
        "marks": ("macron", "élysée", "elysee", "gouvernement",
                  "premier ministre", "assemblée"),
        "feeds": (
            ("Le Monde", "https://www.lemonde.fr/politique/rss_full.xml"),
            ("France Info",
             "https://www.francetvinfo.fr/politique.rss"),
            ("Google Actualités",
             "https://news.google.com/rss/search?q=Macron+président+Élysée"
             "+when:2d&hl=fr&gl=FR&ceid=FR:fr"),
        )},
    "pol_il": {
        "flag": "🇮🇱", "ru": "Израиль", "lang": "mixed",
        "marks": ("айзенкот", "нетаньяху", "кнессет", "правительств",
                  "премьер", "eisenkot", "netanyahu", "knesset",
                  "government", "prime minister", "coalition"),
        # Times of Israel стоит впереди русскоязычного «Курсора» не из-за
        # языка. У «Курсора» в ленте вперемешку новости и колонки — «Бен
        # Каспит считает», «экс-адмирал объяснил», — а колонка это чужое
        # мнение, и пересказывать его от имени канала нельзя. Перевести
        # английскую новость дешевле, чем отличить новость от мнения.
        "feeds": (
            ("The Times of Israel", "https://www.timesofisrael.com/feed/"),
            ("Курсор", "https://cursorinfo.co.il/israel-news/feed/"),
            ("The Jerusalem Post",
             "https://www.jpost.com/rss/rssfeedsisraelnews.aspx"),
            ("Google Новости",
             "https://news.google.com/rss/search?q=Израиль+правительство"
             "+премьер-министр+when:2d&hl=ru&gl=IL&ceid=IL:ru"),
        )},
}

# Тем же, чем бот переводит и пересказывает всё остальное.
MODEL = "claude-haiku-4-5-20251001"

PER_COUNTRY = 3        # столько сообщений уходит в сводку
LINKS_SHOWN = 2        # столько ссылок остаётся под сводкой
FRESH_HOURS = 30       # вчерашнее ещё годится, позавчерашнее нет
SUMMARY_MAX = 420      # четыре страны в одном посте, длиннее не влезет
BODY_MAX = 1200        # столько текста заметки отдаём модели

HEAD = "🏛 <b>Политика за сутки</b>"

SUMMARY_PROMPT = (
    "Ты редактор новостной ленты. Тебе дают сообщения прессы одной "
    "страны за сутки: у каждого заголовок и текст.\n\n"
    "Напиши 2–3 предложения по-русски о том, что произошло.\n\n"
    "Правила:\n"
    "— пиши по тексту сообщения, а не по заголовку. Заголовок почти "
    "всегда громче текста и обещает больше, чем в заметке есть;\n"
    "— если текст заголовок не подтверждает, пиши то, что в тексте;\n"
    "— только факты: кто, что сделал, когда. Без оценок, прогнозов, "
    "последствий и «что это значит»;\n"
    "— если сообщения между собой не связаны, назови главное и не "
    "натягивай общую тему;\n"
    "— имена, должности и названия — как принято по-русски: Macron — "
    "Макрон, Élysée — Елисейский дворец, Knesset — кнессет;\n"
    "— без вступлений, без эмодзи, без разметки, спокойный тон;\n"
    "— если сказать нечего, верни пустую строку."
)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/140.0.0.0 Safari/537.36",
    "Accept": "application/rss+xml, application/xml, text/xml, */*;q=0.8",
}


def _text(raw: str) -> str:
    """Текст из куска RSS: без CDATA, без тегов, в одну строку."""
    text = re.sub(r"<!\[CDATA\[|\]\]>", " ", raw or "")
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", text)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _tag(block: str, name: str) -> str:
    found = re.search(rf"<{name}[^>]*>(.*?)</{name}>", block or "", re.S)
    return _text(found.group(1)) if found else ""


def _link(block: str) -> str:
    found = re.search(r"<link[^>]*>(.*?)</link>", block or "", re.S)
    if found and found.group(1).strip().startswith("http"):
        return found.group(1).strip()
    # Atom: ссылка лежит в атрибуте, а не внутри тега.
    found = re.search(r'<link[^>]*href="([^"]+)"', block or "")
    return found.group(1).strip() if found else ""


def _fresh(block: str) -> bool:
    """Дата публикации в пределах FRESH_HOURS. Нет даты — пропускаем.

    Лента без дат (такие встречаются) иначе выпала бы целиком, а она
    отсортирована по свежести и первые её записи — сегодняшние.
    """
    raw = _tag(block, "pubDate") or _tag(block, "published") or _tag(block, "updated")
    if not raw:
        return True
    try:
        when = parsedate_to_datetime(raw)
    except Exception:
        try:
            when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except Exception:
            return True
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - when < timedelta(hours=FRESH_HOURS)


def _headline(title: str) -> str:
    """Заголовок без хвоста издания: Google дописывает его через тире."""
    parts = re.split(r"\s+[—–-]\s+", title or "")
    return parts[0].strip() if len(parts) > 1 else (title or "").strip()


def parse(xml: str) -> list:
    """[(заголовок, текст, ссылка)] из ленты."""
    out = []
    blocks = re.findall(r"<item>(.*?)</item>", xml or "", re.S)
    if not blocks:
        blocks = re.findall(r"<entry>(.*?)</entry>", xml or "", re.S)
    for block in blocks[:40]:
        title = _headline(_tag(block, "title"))
        if not title or not _fresh(block):
            continue
        body = (_tag(block, "description") or _tag(block, "summary")
                or _tag(block, "content:encoded"))
        # У Google News «описание» — это ссылка с тем же заголовком.
        # Такой текст сводке не помогает, и честнее считать, что его нет.
        if body and _headline(body)[:40].lower() == title[:40].lower():
            body = ""
        out.append((title, body[:BODY_MAX], _link(block)))
    return out


def pick(rows: list, marks) -> list:
    """Сообщения про власть — вперёд, остальные следом.

    Фамилия в заголовке важнее фамилии в тексте: «Нетаньяху призвал
    сторонников» — новость про него, а «бывший глава правительства
    Израиля» внутри чужой заметки — просто уточнение, кто это был.

    Отбрасывать то, что под фильтр не попало, нельзя: в тихий день у
    страны не наберётся трёх заметок с фамилией лидера, и блок исчезнет.
    Исчезнувшая страна читается как «там ничего не было», а это неправда.
    """
    ranked = []
    for order, (title, body, link) in enumerate(rows):
        low_title, low_body = (title or "").lower(), (body or "").lower()
        if any(m in low_title for m in marks):
            rank = 0
        elif any(m in low_body for m in marks):
            rank = 1
        else:
            rank = 2
        ranked.append((rank, order, (title, body, link)))
    ranked.sort(key=lambda x: (x[0], x[1]))
    return [row for _, _, row in ranked[:PER_COUNTRY]]


async def _get(url: str) -> str:
    import httpx
    async with httpx.AsyncClient(timeout=25, follow_redirects=True) as client:
        answer = await client.get(url, headers=HEADERS)
        answer.raise_for_status()
        return answer.text


async def fetch(key: str) -> list:
    """Первая лента страны, которая ответила и дала сообщения."""
    for name, url in COUNTRIES[key]["feeds"]:
        try:
            rows = parse(await _get(url))
        except Exception as e:
            logging.warning(f"Политика: лента {name} не прочиталась: {e}")
            continue
        chosen = pick(rows, COUNTRIES[key]["marks"])
        if chosen:
            return [(t, b, u, name) for t, b, u in chosen]
    return []


def _is_meta(text: str) -> bool:
    """Ответ про исходник, а не про событие — такой в канал не идёт."""
    try:
        import digest
        return digest.is_meta(text)
    except Exception:
        return False


async def summarize(rows: list) -> str:
    """2–3 предложения о том, что произошло. Не вышло — пусто.

    Пусто здесь лучше, чем заголовки: страна просто не появится в
    посте, а выдуманной или крикливой строки в канале не будет.
    """
    if not rows:
        return ""
    try:
        import block4_claude
        client = block4_claude.claude_client
    except Exception:
        return ""
    if client is None:
        return ""
    packed = "\n\n".join(
        f"Заголовок: {t}\nТекст: {b or '(текста нет, только заголовок)'}"
        for t, b, _, _ in rows)
    try:
        answer = await client.messages.create(
            model=MODEL, max_tokens=600, system=SUMMARY_PROMPT,
            messages=[{"role": "user", "content": packed}])
        text = (answer.content[0].text or "").strip()
    except Exception as e:
        logging.warning(f"Политика: сводка не собралась: {e}")
        return ""
    text = text.strip("\"«»").strip()
    if not text or _is_meta(text):
        return ""
    return text[:SUMMARY_MAX].rstrip()


async def refresh() -> int:
    """Обойти четыре страны и сложить в базу. Сколько стран легло."""
    kept = 0
    for key in COUNTRIES:
        rows = await fetch(key)
        if not rows:
            logging.warning(f"Политика: {key} — ни одна лента не дала новостей")
            continue
        summary = await summarize(rows)
        if not summary:
            # Без сводки страна в пост не попадёт. Это нарочно: заголовки
            # вместо пересказа — ровно то, от чего раздел уходил.
            logging.warning(f"Политика: {key} — сводка не собралась, "
                            f"страна пропущена")
            continue
        links = []
        for _, _, url, name in rows[:LINKS_SHOWN]:
            if url.startswith("http") and name not in [n for n, _ in links]:
                links.append((name, url))
        packed = "S\t" + summary.replace("\n", " ")
        for name, url in links:
            packed += f"\nL\t{name}\t{url}"
        await database.save_daily_news(key, packed)
        kept += 1
        await asyncio.sleep(0.5)
    return kept


def _block(meta: dict, content: str) -> str:
    """Один блок страны из того, что лежит в базе."""
    summary, links = "", []
    for row in str(content).splitlines():
        parts = row.split("\t")
        if parts[0] == "S" and len(parts) > 1:
            summary = parts[1].strip()
        elif parts[0] == "L" and len(parts) > 2:
            links.append((parts[1].strip(), parts[2].strip()))
    if not summary:
        return ""
    out = f"{meta['flag']} <b>{meta['ru']}</b>\n{html.escape(summary)}"
    shown = [f'<a href="{html.escape(u)}">{html.escape(n)}</a>'
             for n, u in links if u.startswith("http")]
    if shown:
        out += "\n<i>" + " · ".join(shown) + "</i>"
    return out


async def post_text() -> str:
    """Готовый пост. Пусто — значит публиковать нечего."""
    blocks = []
    for key, meta in COUNTRIES.items():
        got = await database.get_daily_news(key)
        content = got[0] if isinstance(got, (tuple, list)) else got
        if not content:
            continue
        one = _block(meta, content)
        if one:
            blocks.append(one)
    return HEAD + "\n\n" + "\n\n".join(blocks) if blocks else ""


async def headlines() -> list:
    """Заголовки со ссылками из всех стран — строками «• [имя](адрес)».

    Пост собран на HTML и ссылки в нём уже развёрнуты; для просева по
    личным меткам нужна отдельная, однородная форма — та же, в которой
    приходят утренние и медицинские ленты.
    """
    out = []
    for key in COUNTRIES:
        got = await database.get_daily_news(key)
        content = got[0] if isinstance(got, (tuple, list)) else got
        for row in str(content or "").splitlines():
            parts = row.split("\t")
            if parts[0] == "L" and len(parts) > 2 and \
                    parts[2].strip().startswith("http"):
                out.append(f"• [{parts[1].strip()}]({parts[2].strip()})")
    return out
