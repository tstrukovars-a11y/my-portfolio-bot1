# politics.py — что сделали лидеры четырёх стран за сутки.
#
# Раздел читают люди, живущие в разных странах: автор в Израиле,
# читатели в России, Франции, США. Каждому важно своё, и собирать это
# в один «мировой обзор» нельзя — выйдет лента чужих заголовков.
# Поэтому четыре строки, по одной на страну.
#
# Только факты. Никакого разбора, оценок и «что это значит»: в
# политике объяснение от имени канала читается как позиция, а позиция
# в канале, где рядом теннис и рецепты, стоит половины читателей.
# Поэтому здесь нет ни модели, ни промпта — только заголовки и ссылка.
#
# Заголовок берётся как есть, вместе с изданием. Переписывать чужой
# заголовок своими словами — это уже редактура, то есть выбор, что
# считать главным.
import asyncio
import html
import logging
import re
from datetime import datetime, timedelta

import database

# Кого смотрим. Запрос — по должности и имени сразу: «Путин» ловит
# пересказы и цитаты о нём, «президент России» — официальные действия.
# Вместе получается то, что он сделал, а не то, что о нём сказали.
# Каждую страну читаем в её собственной прессе. Русскоязычный поиск про
# чужого президента приносит не то, что он сделал, а то, что о нём
# сказали у нас: по запросу «президент Франции» выпало «Макрон смешон:
# Филиппо раскрыл, как Путин унизил Макрона». Это комментарий, а не
# новость, и в ленту фактов он не годится.
#
# Израиль читаем в израильской русскоязычной прессе: она здесь и есть
# местный источник, переводить нечего.
LEADERS = {
    "pol_ru": {
        "flag": "🇷🇺", "ru": "Россия", "lang": "ru",
        "q": "Путин президент России",
        "hl": "ru", "gl": "RU", "ceid": "RU:ru"},
    "pol_us": {
        "flag": "🇺🇸", "ru": "США", "lang": "en",
        "q": "President White House",
        "hl": "en-US", "gl": "US", "ceid": "US:en"},
    "pol_fr": {
        "flag": "🇫🇷", "ru": "Франция", "lang": "fr",
        "q": "Macron président Élysée",
        "hl": "fr", "gl": "FR", "ceid": "FR:fr"},
    "pol_il": {
        "flag": "🇮🇱", "ru": "Израиль", "lang": "ru",
        "q": "премьер-министр Израиля правительство",
        "hl": "ru", "gl": "IL", "ceid": "IL:ru"},
}

# Тем же, чем бот переводит всё остальное.
MODEL = "claude-haiku-4-5-20251001"

TRANSLATE = (
    "Переводишь заголовки новостей на русский. По одному на строку, "
    "в том же порядке, столько же строк, сколько прислали.\n\n"
    "Это заголовок, а не пересказ: сохраняй длину и сухость. Не "
    "добавляй оценок, не объясняй, не дописывай контекст, которого "
    "в заголовке нет. Имена и должности — как принято по-русски: "
    "Macron — Макрон, Élysée — Елисейский дворец.\n\n"
    "В ответе только строки перевода, без нумерации и пояснений."
)


async def translate(titles: list) -> list:
    """Заголовки по-русски. Не вышло — возвращаем как есть.

    Перевод заголовка — работа механическая: выбор, что считать
    главным, остаётся за изданием. Поэтому он здесь допустим, а
    пересказ своими словами — нет.
    """
    if not titles:
        return []
    try:
        import block4_claude
        client = block4_claude.claude_client
    except Exception:
        return titles
    if client is None:
        return titles
    try:
        answer = await client.messages.create(
            model=MODEL, max_tokens=1000, system=TRANSLATE,
            messages=[{"role": "user", "content": "\n".join(titles)}])
        lines = [x.strip() for x in (answer.content[0].text or "").splitlines()
                 if x.strip()]
    except Exception as e:
        logging.warning(f"Политика: заголовки не перевелись: {e}")
        return titles
    # Строк пришло не столько — доверять сопоставлению нельзя:
    # переведённый заголовок встанет не к своей новости.
    return lines if len(lines) == len(titles) else titles

FEED = ("https://news.google.com/rss/search?q={q}+when:1d"
        "&hl={hl}&gl={gl}&ceid={ceid}")

PER_COUNTRY = 2        # больше двух заголовков на страну — это уже лента
FRESH_HOURS = 30       # вчерашнее ещё годится, позавчерашнее нет

HEAD = "🏛 <b>Политика за сутки</b>"
TAIL = ("<i>Источники — пресса самих стран, заголовки переведены. "
        "Это лента, а не разбор: мнения канала здесь нет.</i>")
EMPTY = "за сутки ничего заметного"


def _clean(title: str) -> str:
    """Заголовок без хвоста издания: Google дописывает его через тире."""
    text = html.unescape(title or "").strip()
    # Длинное тире с пробелами — именно разделитель, а не часть фразы.
    parts = re.split(r"\s+[—–-]\s+", text)
    return parts[0].strip() if len(parts) > 1 else text


def _source(title: str) -> str:
    text = html.unescape(title or "")
    parts = re.split(r"\s+[—–-]\s+", text)
    return parts[-1].strip() if len(parts) > 1 else ""


def parse(xml: str, limit: int = PER_COUNTRY) -> list:
    """[(заголовок, издание, ссылка)] из ленты Google News."""
    out = []
    for block in re.findall(r"<item>(.*?)</item>", xml or "", re.S)[:limit * 2]:
        title = re.search(r"<title>(.*?)</title>", block, re.S)
        link = re.search(r"<link>(.*?)</link>", block, re.S)
        if not title:
            continue
        head = _clean(title.group(1))
        if not head:
            continue
        out.append((head, _source(title.group(1)),
                    (link.group(1).strip() if link else "")))
        if len(out) >= limit:
            break
    return out


async def fetch(key: str) -> list:
    meta = LEADERS[key]
    url = FEED.format(q=meta["q"].replace(" ", "+"), hl=meta["hl"],
                      gl=meta["gl"], ceid=meta["ceid"])
    try:
        import httpx
        async with httpx.AsyncClient(timeout=25, follow_redirects=True) as client:
            answer = await client.get(url, headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                              "AppleWebKit/537.36 (KHTML, like Gecko) "
                              "Chrome/140.0.0.0 Safari/537.36"})
            answer.raise_for_status()
            return parse(answer.text)
    except Exception as e:
        logging.warning(f"Политика: лента {key} не прочиталась: {e}")
        return []


async def refresh() -> int:
    """Обойти четыре ленты и сложить в базу. Возвращает, сколько стран легло."""
    kept = 0
    for key in LEADERS:
        rows = await fetch(key)
        if not rows:
            continue
        if LEADERS[key].get("lang") != "ru":
            titles = await translate([t for t, _, _ in rows])
            rows = [(titles[i], rows[i][1], rows[i][2])
                    for i in range(len(rows))]
        packed = "\n".join(f"{t}\t{s}\t{u}" for t, s, u in rows)
        await database.save_daily_news(key, packed)
        kept += 1
        await asyncio.sleep(0.5)
    return kept


async def post_text() -> str:
    """Готовый пост. Пусто — значит публиковать нечего."""
    lines = []
    for key, meta in LEADERS.items():
        got = await database.get_daily_news(key)
        content = got[0] if isinstance(got, (tuple, list)) else got
        if not content:
            continue
        country = []
        for row in str(content).splitlines():
            parts = row.split("\t")
            if not parts[0].strip():
                continue
            head = html.escape(parts[0])
            where = f" <i>{html.escape(parts[1])}</i>" if len(parts) > 1 and parts[1] else ""
            link = parts[2] if len(parts) > 2 and parts[2].startswith("http") else ""
            country.append(f'• <a href="{html.escape(link)}">{head}</a>{where}'
                           if link else f"• {head}{where}")
        if country:
            lines.append(f"{meta['flag']} <b>{meta['ru']}</b>\n"
                         + "\n".join(country))

    if not lines:
        return ""
    return HEAD + "\n\n" + "\n\n".join(lines) + "\n\n" + TAIL
