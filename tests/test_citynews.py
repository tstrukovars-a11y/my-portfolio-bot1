"""Новости своего города — в личке, рядом с погодой.

Проверяем то, из-за чего сводка была бы бесполезной: ссылки через
счётчик Bing вместо изданий, одно событие пятью строками, прошлогодняя
заметка под видом новости.
"""
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import citynews


def item(title, description="", link="https://example.ru/a", when=None):
    stamp = format_datetime(when or datetime.now(timezone.utc))
    return (f"<item><title>{title}</title>"
            f"<description>{description}</description>"
            f"<link>{link}</link><pubDate>{stamp}</pubDate></item>")


def test_ссылка_ведёт_в_издание_а_не_в_счётчик():
    """Bing отдаёт свой переходник, и источником у всех пяти новостей
    оказывался «bing.com»."""
    wrapped = ("http://www.bing.com/news/apiclick.aspx?ref=FexRss&aid="
               "&tid=abc&url=https%3a%2f%2friamo.ru%2fnews%2fobschestvo"
               "%2fv-himkah-rejd%2f&c=123&mkt=ru-ru")
    assert citynews.unwrap(wrapped) == "https://riamo.ru/news/obschestvo/v-himkah-rejd/"
    assert citynews._source(citynews.unwrap(wrapped)) == "riamo.ru"


def test_прямую_ссылку_не_трогаем():
    direct = "https://www.interfax.ru/world/1134969"
    assert citynews.unwrap(direct) == direct


def test_одно_событие_одной_строкой():
    """«Скариоло согласовал переход в „Хапоэль Тель-Авив“» и то же
    самое с дописанным хвостом — это одна новость, а не две."""
    xml = ("<rss>"
           + item("Серджо Скариоло согласовал переход в «Хапоэль Тель-Авив»")
           + item("Скариоло согласовал переход в «Хапоэль Тель-Авив» "
                  "на место Итудиса")
           + item("В Химках провели рейд против зацепинга")
           + "</rss>")
    rows = citynews.parse(xml)
    assert len(rows) == 2


def test_прошлогоднее_не_новость():
    old = datetime.now(timezone.utc) - timedelta(days=200)
    xml = "<rss>" + item("Чем запомнился клуб «Химки»", when=old) + "</rss>"
    assert citynews.parse(xml) == []


def test_без_даты_оставляем():
    """Лента без дат отсортирована по свежести — выбрасывать её нельзя."""
    xml = ("<rss><item><title>Без даты</title><description>текст</description>"
           "<link>https://example.ru/a</link></item></rss>")
    assert len(citynews.parse(xml)) == 1


def test_в_сводке_текст_заметки_а_не_только_заголовок():
    """Заголовок написан, чтобы по нему нажали. Человеку в личке нужно
    знать, что случилось, а не получить пять обещаний."""
    xml = "<rss>" + item(
        "В Химках провели рейд",
        "Представители народной дружины 10 декабря проверили станцию "
        "«Химки» и побеседовали с пассажирами о безопасности.") + "</rss>"
    text = citynews.post_text("Химки", citynews.parse(xml))
    assert "народной дружины" in text
    assert "example.ru" in text


def test_страна_в_запрос_не_идёт():
    """По «Париж, Франция» ищутся обзоры страны, а не городские новости."""
    assert citynews.city_of("Париж, Франция") == "Париж"
    assert citynews.city_of("Химки") == "Химки"
    assert citynews.city_of("") == ""


def test_язык_человека_а_не_страна_где_он_живёт():
    """Русскоязычный в Тель-Авиве хочет читать про Тель-Авив по-русски."""
    assert citynews.market_for("ru") == "ru-RU"
    assert citynews.market_for("fr") == "fr-FR"
    assert citynews.market_for("he") == "he-IL"
    assert citynews.market_for("") == citynews.DEFAULT_MARKET
    assert citynews.market_for("zz") == citynews.DEFAULT_MARKET


def test_пустая_лента_не_ломает_сводку():
    assert citynews.post_text("Химки", []) == ""


def test_кнопки_ведут_туда_же_куда_погода():
    """Новости и погода — про одно и то же место, и место меняется
    в одном месте."""
    data = [b.callback_data
            for row in citynews.keyboard().inline_keyboard for b in row]
    assert data == ["city_news", "wx_again", "wx_change"]


def test_кнопка_новостей_стоит_рядом_с_погодой():
    import weather
    data = [b.callback_data
            for row in weather._again_kb().inline_keyboard for b in row]
    assert "city_news" in data, (
        "ради этого всё и делалось: новости там же, где прилетает погода")


def test_ссылки_экранируются():
    """В заголовке бывает «&», и Telegram на нём роняет разбор HTML."""
    xml = "<rss>" + item("Сталь &amp; бетон", "текст",
                         "https://example.ru/a?x=1&amp;y=2") + "</rss>"
    text = citynews.post_text("Химки", citynews.parse(xml))
    assert "&amp;" in text
    assert "Сталь & бетон" not in text
