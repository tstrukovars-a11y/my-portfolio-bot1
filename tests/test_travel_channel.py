# Подпись места в канале путешествий.
#
# Сверху место мешало: в ленте первым читается заголовок, и вместо
# начала рассказа человек получал адрес — «Ницца · Франция», когда ещё
# не знает, о чём речь. Внизу та же строка работает как подпись под
# фотографией: дочитал — и видишь, где это было.
#
# Главная ловушка переноса: подпись к фотографии обрезается по тысяче
# знаков и обрезается с конца, то есть ровно там, где теперь стоит
# место. Длинный рассказ молча съедал бы то, ради чего всё делалось.
from conftest import run

import travel_channel as tc


def test_the_place_stands_under_the_text():
    out = tc._post_text("Франция", "Ницца", "Набережная тянется шесть километров.")
    assert out.startswith("Набережная"), "место снова оказалось заголовком"
    assert out.rstrip().endswith("Ницца")


def test_both_country_and_city_are_named():
    out = tc._post_text("Франция", "Ницца", "Текст.")
    assert "Франция" in out and "Ницца" in out


def test_the_country_comes_first():
    """По стране ищут и по стране вспоминают, а город без страны
    половине читателей ничего не говорит."""
    out = tc._post_text("Франция", "Ницца", "Текст.")
    assert out.index("Франция") < out.index("Ницца")


def test_the_flag_stays_with_the_country():
    out = tc._post_text("Франция", "Ницца", "Текст.")
    assert "🇫🇷 Франция" in out


def test_a_place_without_a_city_still_names_the_country():
    out = tc._post_text("Франция", "", "Текст.")
    assert out.rstrip().endswith("Франция")
    assert "·" not in out.rsplit("📍", 1)[-1]


def test_a_post_without_a_place_gets_no_empty_line():
    assert tc._post_text("", "", "Текст.") == "Текст."


def test_a_long_story_is_cut_but_the_place_survives():
    """Подпись режется с конца — значит, резать надо рассказ, а не
    адрес: без последней фразы пост остаётся постом, без страны и
    города это снимок без подписи."""
    long = "Набережная тянется шесть километров. " * 40
    out = tc._post_text("Франция", "Ницца", long, tc.MAX_CAPTION)
    assert len(out) <= tc.MAX_CAPTION
    assert out.rstrip().endswith("📍 🇫🇷 Франция · Ницца")


def test_a_cut_story_says_it_was_cut():
    long = "Набережная тянется шесть километров. " * 40
    out = tc._post_text("Франция", "Ницца", long, tc.MAX_CAPTION)
    assert "…" in out.split("📍")[0]


def test_a_short_story_is_not_touched():
    out = tc._post_text("Франция", "Ницца", "Коротко.", tc.MAX_CAPTION)
    assert out.startswith("Коротко.")
    assert "…" not in out


def test_the_sender_knows_which_limit_applies():
    """У поста с фотографией подпись короче вчетверо. Один предел на
    оба случая обрезал бы текстовые посты впустую — или пропускал бы
    слишком длинную подпись, и пост не вышел бы вовсе."""
    source = open("travel_channel.py", encoding="utf-8").read()
    assert "MAX_CAPTION if photo else MAX_MESSAGE" in source
    assert "body[:MAX_CAPTION]" not in source, \
        "обрезка вернулась в отправку и снова срежет место"


def test_an_edit_looks_exactly_like_a_new_post():
    """Иначе правка меняет не только текст, но и оформление, и это
    видно как мигание."""
    source = open("travel_channel.py", encoding="utf-8").read()
    body = source[source.index("async def _run"):]
    assert body.count("_post_text(") == 1, \
        "вид поста собирается в двух местах — они разойдутся"


# --- язык в поездке ----------------------------------------------------
#
# Уроки собраны как раз под дорогу — аэропорт, отель, такси, аптека,
# касса, — но попасть в них можно было только из меню бота, с восьми тем
# вглубь. Читатель поста про Стамбул о них не знал вовсе.

def test_под_постом_о_поездке_есть_язык(settings):
    import digest
    settings[digest.BOT_KEY] = "@AkcentBot"
    row = run(digest._lang_row("travel", "Стамбул · 🇹🇷 Турция"))
    assert row and "🎧" in row[0].text


def test_кнопка_только_у_путешествий(settings):
    import digest
    settings[digest.BOT_KEY] = "@AkcentBot"
    for section in ("books", "recipes", "genetics", "art"):
        assert run(digest._lang_row(section, "что угодно")) is None


def test_известная_страна_ведёт_прямо_к_своему_языку(settings):
    """Нажал под постом про Францию — выбирать из трёх уже не должен."""
    import digest
    settings[digest.BOT_KEY] = "@AkcentBot"
    assert run(digest._lang_row("travel", "Живерни · 🇫🇷 Франция"))[0].url \
        .endswith("start=lang_fr")
    assert run(digest._lang_row("travel", "Яффо · 🇮🇱 Израиль"))[0].url \
        .endswith("start=lang_he")
    assert run(digest._lang_row("travel", "Эдинбург · 🏴 Шотландия"))[0].url \
        .endswith("start=lang_en")


def test_языка_которого_нет_не_обещаем(settings):
    """Турецкого мы не записали — ведём на общий выбор, там английский."""
    import digest
    settings[digest.BOT_KEY] = "@AkcentBot"
    assert run(digest._lang_row("travel", "Стамбул · 🇹🇷 Турция"))[0].url \
        .endswith("start=lang")


def test_обещанные_страны_действительно_записаны():
    """Ссылка на язык, которого нет в lang.json, ведёт в пустоту."""
    import digest
    import lang
    assert set(digest.TRAVEL_LANGS.values()) <= set(lang.content())


def test_ссылка_открывает_уроки_а_не_приветствие():
    """Общий /start начинается с приветствия и меню из восьми разделов —
    то есть прячет то, ради чего человек нажал."""
    import inspect
    import re as _re
    import lang
    body = inspect.getsource(lang.start_lang)
    assert _re.search(r"\^/start\\s\+lang", body), "ссылка ловится не той меткой"
    assert "_topics" in body, "названный язык всё равно спрашивают заново"
