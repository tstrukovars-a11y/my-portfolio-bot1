"""Политика: в пост идёт пересказ по тексту, а не чужой заголовок.

Первая версия раздела выкладывала заголовки ссылками. Заголовок
продаёт переход, а не рассказывает, что случилось, — и читатель
получал четыре обещания вместо четырёх новостей. Тесты держат три
вещи: что текст заметки доходит до сводки, что страна не исчезает
из поста в тихий день, и что служебной приписки внизу больше нет.
"""
import asyncio
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import politics


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def item(title, description="", link="https://example.com/a", when=None):
    stamp = format_datetime(when or datetime.now(timezone.utc))
    return (f"<item><title>{title}</title>"
            f"<description>{description}</description>"
            f"<link>{link}</link><pubDate>{stamp}</pubDate></item>")


def test_description_becomes_body():
    """Первый абзац заметки — это и есть содержание."""
    xml = "<rss>" + item("Громкий заголовок", "Спокойный текст о том, "
                         "что на самом деле произошло.") + "</rss>"
    rows = politics.parse(xml)
    assert rows[0][0] == "Громкий заголовок"
    assert "на самом деле" in rows[0][1]


def test_google_description_is_not_body():
    """У Google News «описание» — ссылка с тем же заголовком.

    Если считать его текстом, сводка получится по заголовку второй раз —
    ровно то, от чего раздел уходил.
    """
    title = "Айзенкот провел первое заседание правительства"
    xml = ("<rss>" + item(title, f'<a href="https://news.google.com/x">'
                          f'{title}</a>&nbsp; Интерфакс') + "</rss>")
    assert politics.parse(xml)[0][1] == ""


def test_old_items_dropped():
    old = datetime.now(timezone.utc) - timedelta(hours=politics.FRESH_HOURS + 5)
    xml = "<rss>" + item("Позавчерашнее", "текст", when=old) + "</rss>"
    assert politics.parse(xml) == []


def test_item_without_date_stays():
    """Лента без дат отсортирована по свежести — выбрасывать её нельзя."""
    xml = "<rss><item><title>Без даты</title>" \
          "<description>текст</description>" \
          "<link>https://example.com/a</link></item></rss>"
    assert len(politics.parse(xml)) == 1


def test_title_match_outranks_body_match():
    """«Нетаньяху призвал» — новость про него.

    «Бывший глава правительства Израиля» внутри чужой заметки — всего
    лишь уточнение, кто это был, и наверх такая заметка не идёт.
    """
    rows = [("Погода в Тель-Авиве", "бывший глава правительства отдыхал", ""),
            ("Нетаньяху призвал сторонников", "текст", "")]
    picked = politics.pick(rows, ("нетаньяху", "правительств"))
    assert picked[0][0] == "Нетаньяху призвал сторонников"


def test_unmatched_items_kept_as_tail():
    """В тихий день страна всё равно должна появиться.

    Пустой блок читается как «там ничего не было», а это неправда.
    """
    rows = [("Про урожай", "текст", ""), ("Про дороги", "текст", "")]
    assert len(politics.pick(rows, ("путин",))) == 2


def test_block_shows_summary_and_source():
    meta = {"flag": "🇮🇱", "ru": "Израиль"}
    packed = "S\tАйзенкот провёл первое заседание кабинета.\n" \
             "L\tКурсор\thttps://cursorinfo.co.il/a"
    out = politics._block(meta, packed)
    assert "первое заседание" in out
    assert 'href="https://cursorinfo.co.il/a"' in out
    assert "Курсор" in out


def test_block_without_summary_is_empty():
    """Без пересказа страну в пост не ставим — заголовков тут больше нет."""
    assert politics._block({"flag": "🇫🇷", "ru": "Франция"},
                           "L\tLe Monde\thttps://lemonde.fr/a") == ""


def test_post_has_no_disclaimer(monkeypatch):
    """Приписка про источники и мнение канала убрана как лишняя."""
    store = {"pol_ru": "S\tПересказ.\nL\tИнтерфакс\thttps://interfax.ru/a"}

    async def fake(key):
        return (store.get(key), None)

    monkeypatch.setattr(politics.database, "get_daily_news", fake)
    text = run(politics.post_text())
    assert "Пересказ." in text
    assert "мнения канала" not in text
    assert "Источники —" not in text


def test_empty_when_nothing_stored(monkeypatch):
    async def fake(key):
        return (None, None)

    monkeypatch.setattr(politics.database, "get_daily_news", fake)
    assert run(politics.post_text()) == ""
