# Сборка поста и расписание дня.
#
# Две вещи, за которые отвечает этот файл, стоят дорого: маркировка
# рекламы, которая обязана остаться в самом объявлении, и порядок
# выпусков, который на выходных сдвигается.
from datetime import datetime

import pytest

from conftest import run

import digest

ПОМЕТКИ = ("\n\nРеклама. ООО «ЛитРес», ИНН 7719571260, erid: 2Vfn1AbC\n"
           "Реклама. АО «Читай-город», ИНН 7710000000, erid: 2Vfn9XyZ")


# --- маркировка не должна уезжать из поста ----------------------------

def test_short_post_keeps_everything():
    text = "Заголовок\n\nКороткое описание."
    assert digest._fit(text, ПОМЕТКИ, True) == text + ПОМЕТКИ


def test_long_post_loses_description_not_the_marking():
    text = "Заголовок\n\n" + "Очень длинное описание книги. " * 80
    out = digest._fit(text, ПОМЕТКИ, True)
    assert len(out) <= digest.MAX_CAPTION
    assert out.endswith(ПОМЕТКИ)
    assert "erid: 2Vfn9XyZ" in out


def test_message_without_media_has_a_bigger_limit():
    text = "Заголовок\n\n" + "Длинное описание. " * 200
    out = digest._fit(text, ПОМЕТКИ, False)
    assert len(out) <= digest.MAX_MESSAGE
    assert out.endswith(ПОМЕТКИ)


def test_cut_does_not_break_a_word():
    text = "Заголовок\n\n" + "слово " * 400
    out = digest._fit(text, ПОМЕТКИ, True)
    assert "слов…" not in out


# --- рекламный токен --------------------------------------------------

def test_erid_is_taken_from_the_link():
    assert digest._erid("https://ad.ru/?erid=2Vfn1AbC&x=1") == "2Vfn1AbC"


def test_no_erid_no_invention():
    assert digest._erid("https://www.litres.ru/book/a/") == ""
    assert digest._erid("") == ""


# --- расписание -------------------------------------------------------

def test_weekday_schedule_is_untouched():
    friday = datetime(2026, 9, 4)
    assert digest._slot_at("08:00", "morning", friday) == (8, 0)
    assert digest._slot_at("08:40", "results", friday) == (8, 40)


def test_weekend_morning_block_moves_an_hour_later():
    saturday = datetime(2026, 9, 5)
    assert digest._slot_at("08:00", "morning", saturday) == (9, 0)
    assert digest._slot_at("08:40", "results", saturday) == (9, 40)
    assert digest._slot_at("09:30", "tennis", saturday) == (10, 30)


def test_weekend_keeps_the_order_of_the_day():
    """Сдвиг одного утра пустил бы итоги матчей раньше него."""
    sunday = datetime(2026, 9, 6)
    times = [digest._slot_at(at, slot, sunday) for at, slot, _ in digest.SCHEDULE]
    assert times == sorted(times)


def test_afternoon_stays_where_it_was():
    """На час уезжает только утренний блок. Медицина теперь в нём —
    она идёт сразу за политикой, — а дневные слоты стоят где стояли."""
    saturday = datetime(2026, 9, 5)
    assert digest._slot_at("14:30", "puzzle", saturday) == (14, 30)
    assert digest._slot_at("09:30", "genetics", saturday) == (10, 30)


# --- фраза дня --------------------------------------------------------

def test_motto_is_the_same_all_day_and_changes_tomorrow():
    day = datetime(2026, 9, 7)
    assert digest._motto(day) == digest._motto(datetime(2026, 9, 7, 23, 59))
    assert digest._motto(day) != digest._motto(datetime(2026, 9, 8))


def test_weekend_motto_comes_from_the_gentler_list():
    assert digest._motto(datetime(2026, 9, 5)) in digest.MOTTOS_WEEKEND
    assert digest._motto(datetime(2026, 9, 7)) in digest.MOTTOS


def test_mottos_do_not_break_markdown():
    """Выпуск разбирается как Markdown: звёздочка уронит всё сообщение."""
    for phrase in digest.MOTTOS + digest.MOTTOS_WEEKEND:
        assert not set(phrase) & set("_*`[")


# --- магазины раздела -------------------------------------------------

def test_several_shops_one_per_line(settings):
    settings["shop_url_books"] = ("📱 Литрес | https://a.ru/?q={q}\n"
                                 "📗 Читай-город | https://b.ru/?q={q}")
    found = run(digest._shop_templates("books"))
    assert [label for label, _ in found] == ["📱 Литрес", "📗 Читай-город"]


def test_single_line_behaves_as_before(settings):
    settings["shop_url_books"] = "https://a.ru/?q={q}"
    label, template = run(digest._shop_template("books"))
    assert label is None and template == "https://a.ru/?q={q}"


def test_query_is_substituted_and_encoded():
    url = digest._shop_url("https://a.ru/?q={q}&s={sub}",
                           "Бен Хоровиц — Легко не будет", "books")
    assert "%D0%91%D0%B5%D0%BD" in url      # «Бен» в процентной кодировке
    assert url.endswith("s=books")
    assert "—" not in url


def test_shop_label_by_host():
    assert digest._shop_label("https://www.litres.ru/x") == "📱 Литрес"
    assert digest._shop_label("https://unknown.example/x") == "🛒 Купить"


def test_buttons_are_laid_out_two_per_row():
    row = ["a", "b", "c", "d"]
    assert digest._pairs(row) == [["a", "b"], ["c", "d"]]
    assert digest._pairs(["a"]) == [["a"]]
    assert digest._pairs([]) == []


# --- пометка о рекламе ------------------------------------------------
#
# Вид пометки задан не нами: так её оформляют рекламодатели, и по ней
# проверяющий узнаёт рекламу с первого взгляда.

def test_mark_looks_like_the_advertisers_write_it(settings):
    settings["shop_note_litres"] = "РЕКЛАМА. ООО «ЛитРес». ИНН 7719571260"
    mark = run(digest._ad_mark("https://www.litres.ru/book/a?erid=2Vtzqvwp4GN"))
    assert mark == "РЕКЛАМА. ООО «ЛитРес». ИНН 7719571260. ERID: 2Vtzqvwp4GN"


def test_trailing_period_is_not_doubled(settings):
    settings["shop_note_litres"] = "РЕКЛАМА. ООО «ЛитРес». ИНН 7719571260."
    mark = run(digest._ad_mark("https://www.litres.ru/a?erid=2Vabc"))
    assert ".. ERID" not in mark
    assert mark.endswith(". ERID: 2Vabc")


def test_advertiser_is_found_behind_the_network(settings):
    """У ссылки через сеть в адресе стоит сеть, а магазин внутри параметра.

    По одному хосту рекламодатель не находился, и в пост уходил голый
    токен — без ООО и ИНН, то есть неполная маркировка.
    """
    settings["shop_note_litres"] = "РЕКЛАМА. ООО «ЛитРес». ИНН 7719571260"
    url = ("https://ad.advcake.ru/click?erid=2Vtzqvwp4GN"
           "&ulp=https%3A%2F%2Fwww.litres.ru%2Fbook%2Fa")
    assert "ООО «ЛитРес»" in run(digest._ad_mark(url))


def test_token_alone_when_advertiser_is_unknown(settings):
    assert run(digest._ad_mark("https://unknown.example/x?erid=2Vabc")) == "ERID: 2Vabc"


def test_no_link_no_mark(settings):
    assert run(digest._ad_mark("https://www.litres.ru/book/a/")) == ""


# --- имя бота ---------------------------------------------------------

class _Me:
    def __init__(self, username):
        self.username = username


class _Bot:
    def __init__(self, username):
        self._me = _Me(username)

    async def get_me(self):
        return self._me


def test_new_name_is_picked_up(settings):
    """Имя меняют в BotFather, а бот узнаёт о нём только при запуске."""
    settings[digest.BOT_KEY] = "old_bot"
    assert run(digest.refresh_bot_name(_Bot("accent_hub_bot"))) is True
    assert settings[digest.BOT_KEY] == "accent_hub_bot"


def test_same_name_is_not_rewritten(settings):
    settings[digest.BOT_KEY] = "accent_hub_bot"
    assert run(digest.refresh_bot_name(_Bot("accent_hub_bot"))) is False


def test_telegram_silence_does_not_erase_the_name(settings):
    """Потерять известное имя хуже, чем не узнать новое."""
    settings[digest.BOT_KEY] = "accent_hub_bot"

    class Broken:
        async def get_me(self):
            raise RuntimeError("нет сети")

    assert run(digest.refresh_bot_name(Broken())) is False
    assert settings[digest.BOT_KEY] == "accent_hub_bot"


# --- обзор генетики ---------------------------------------------------
#
# Источники англоязычные: термины в переводе плывут. Значит, сводка —
# единственное место, где читатель вообще поймёт, о чём речь, и без неё
# блок публиковать нельзя.

def test_genetics_block_needs_a_summary(monkeypatch, settings):
    async def headlines():
        return "US scientists map the genome of…"

    async def no_summary(*args, **kwargs):
        return ""

    monkeypatch.setattr(digest, "_genetics_text", headlines)
    monkeypatch.setattr(digest, "_summary", no_summary)
    assert run(digest._genetics_post()) == ""


def test_genetics_block_is_skipped_without_headlines(monkeypatch, settings):
    async def nothing():
        return ""

    monkeypatch.setattr(digest, "_genetics_text", nothing)
    assert run(digest._genetics_post()) == ""


def test_genetics_block_shows_summary_and_links(monkeypatch, settings):
    async def headlines():
        return "[Первый](http://a)\n[Второй](http://b)\n[Третий](http://c)\n[Лишний](http://d)"

    async def summary(text, prompt, key, what):
        return "Короткий разбор."

    monkeypatch.setattr(digest, "_genetics_text", headlines)
    monkeypatch.setattr(digest, "_summary", summary)
    post = run(digest._genetics_post())
    assert "Новости медицины" in post and "Короткий разбор" in post
    assert "Первый" in post and "Лишний" not in post, "в пост лезет всё подряд"


def test_genetics_prompt_forbids_medical_advice():
    """Канал ведёт врач, и намёк на рекомендацию здесь дороже ошибки."""
    low = digest.GEN_PROMPT.lower()
    assert "нельзя" in low
    assert "мышах" in low or "клетках" in low, "нет запрета выдавать опыт за лечение"
    assert "учёные доказали" in low


def test_summaries_do_not_share_a_slot():
    """Одна настройка на две темы — и генетика затрёт экономику."""
    assert digest.GEN_SUMMARY_KEY != digest.SUMMARY_KEY


def test_rates_heading_has_no_time_of_day():
    """Блок выходит утром, но заголовок об этом молчать обязан: тот же
    текст показывается по кнопке в любой час."""
    import re

    import fx_rates

    assert "утром" not in fx_rates.morning_block.__doc__.split("\n")[0].lower()
    source = open(fx_rates.__file__, encoding="utf-8").read()
    head = re.search(r'"💱 \*([^*]+)\*', source)
    assert head, "заголовок блока курсов не найден"
    assert not any(word in head.group(1).lower()
                   for word in ("утр", "вечер", "сегодня", "ночь"))


# --- вступление, которого не просили ----------------------------------
#
# Промпт запрещает вступления, модель их всё равно приписывает. Просить
# второй раз бесполезно: срезаем механически.

@pytest.mark.parametrize("text,expected", [
    ("Вот сводка по заголовкам:\n\nГеном прочитан.", "Геном прочитан."),
    ("Краткий обзор: геном прочитан.", "геном прочитан."),
    ("Сводка:\nГеном прочитан.", "Геном прочитан."),
    ("  Геном прочитан.  ", "Геном прочитан."),
])
def test_intro_is_cut_off(text, expected):
    assert digest._no_intro(text) == expected


@pytest.mark.parametrize("text", [
    "Главное: геном пшеницы прочитан.",
    "Учёные из Израиля: работа идёт третий год.",
    "Итого получилось три исследования, и все на мышах.",
])
def test_real_text_is_not_cut(text):
    """Узкое правило: двоеточие бывает и в живой фразе."""
    assert digest._no_intro(text) == text


def test_empty_summary_stays_empty():
    assert digest._no_intro("") == ""
    assert digest._no_intro(None) == ""


# --- источники --------------------------------------------------------

def test_sources_become_links():
    """Лента приходит в markdown, служебные экраны — в HTML: без перевода
    читатель увидел бы квадратные скобки вместо ссылок."""
    out = digest._sources_html("[Genome mapped](http://a)\n[CRISPR](http://b)")
    assert '<a href="http://a">Genome mapped</a>' in out
    assert out.count("•") == 2


def test_sources_survive_a_line_without_a_link():
    out = digest._sources_html("просто строка")
    assert "просто строка" in out and "<a" not in out


def test_channel_block_names_its_sources(monkeypatch, settings):
    async def headlines():
        return "[Первый](http://a)\n[Второй](http://b)"

    async def summary(text, prompt, key, what):
        return "Разбор."

    monkeypatch.setattr(digest, "_genetics_text", headlines)
    monkeypatch.setattr(digest, "_summary", summary)
    post = run(digest._genetics_post())
    assert "Источники" in post and "http://a" in post


# --- метки в генетике --------------------------------------------------
#
# Врач-генетик просила не пропускать наследственные опухоли. Пропущенная
# новость здесь — не досадная мелочь: ради неё и читают ленту.

@pytest.mark.parametrize("line,expected", [
    ("BRCA1 carriers study", "BRCA"),
    ("Novel 5382insC findings", "5382insC"),
    ("A 185delAG variant described", "185delAG"),
    ("6174delT in a new cohort", "6174delT"),
    ("Olaparib trial results", "olaparib"),
])
def test_watched_words_are_found(line, expected):
    hits = digest.gen_hits(line, digest.GEN_WATCH_DEFAULT)
    assert any(expected.lower() == h.lower() for h in hits), hits


def test_similar_mutations_are_caught_by_shape():
    """«И похожие» — это форма записи, а не список: таких вариантов сотни,
    и перечислить их заранее нельзя."""
    assert digest.gen_hits("The 1100delC variant", []) == ["1100delC"]
    assert digest.gen_hits("c.68_69del reported", [])


def test_ordinary_news_is_not_marked():
    assert digest.gen_hits("Ancient wheat genome sequenced",
                           digest.GEN_WATCH_DEFAULT) == []


def test_one_headline_gives_one_hit():
    """«BRCA» и «BRCA1» в одной строке — одна находка, а не две."""
    hits = digest.gen_hits("BRCA1 and BRCA2 compared", ["BRCA", "BRCA1", "BRCA2"])
    assert len(hits) == 1


def test_marked_headlines_rise_to_the_top():
    lines = ["Wheat genome", "BRCA1 study", "Rice genome"]
    assert digest.gen_sort(lines, digest.GEN_WATCH_DEFAULT)[0] == "BRCA1 study"


def test_sorting_keeps_everything():
    lines = ["A", "BRCA1", "B"]
    assert sorted(digest.gen_sort(lines, ["BRCA"])) == sorted(lines)


def test_watch_list_can_be_emptied_without_breaking_shape_rule(settings):
    """Даже с пустым списком мутации ловятся: правило не зависит от слов."""
    settings[digest.GEN_WATCH_KEY] = "[]"
    assert run(digest.gen_watch()) == []
    assert digest.gen_hits("5382insC", [])


def test_broken_watch_list_falls_back(settings):
    settings[digest.GEN_WATCH_KEY] = "не json"
    assert "BRCA" in run(digest.gen_watch())


# --- помощь со звонком под публикацией ---------------------------------
#
# Человек читает про поездку — и ровно там у него возникает «а как я
# позвоню». По разделам никто не ходит; кнопка должна стоять там, где
# вопрос рождается, а не там, где её удобно положить.

@pytest.mark.parametrize("section", ["morning", "genetics", "books", "puzzle"])
def test_call_row_is_only_for_travel(section, settings, monkeypatch):
    """Кнопка, пришитая ко всему подряд, перестаёт замечаться целиком."""
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://bot.example.com")
    assert run(digest._call_row("travel")) is not None
    assert run(digest._call_row(section)) is None


def test_call_row_needs_a_public_address(settings, monkeypatch):
    """Микрофон браузер даёт только на https: локально кнопки нет."""
    monkeypatch.delenv("RENDER_EXTERNAL_URL", raising=False)
    assert run(digest._call_row("travel")) is None


def test_call_sections_can_be_changed(settings, monkeypatch):
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://bot.example.com")
    settings[digest.CALL_KEY] = "books"
    assert run(digest._call_row("books")) is not None
    assert run(digest._call_row("travel")) is None


# --- кнопки под постом генетики ---------------------------------------
#
# Обе пропадают молча: разбор — когда дерево не опубликовано, клуб —
# когда не задана ссылка. В канале это выглядит не поломкой, а постом
# без кнопок, и узнать об этом можно только от читателя. Так уже было:
# кнопка разбора существовала в коде, а под постом её не видели.

from conftest import run


def test_под_медициной_кнопка_делает_то_что_обещает(settings):
    """«Спросить про анализы» вела в общий чат: человек с заключением
    на руках приходил туда и ждал, пока кто-нибудь ответит. Кнопка
    обещала разбор его бумаги, а давала чужую переписку."""
    settings["digest_club_link"] = "https://t.me/club"
    settings["bot_username"] = "AkcentBot"
    rows = run(digest._genetics_rows(None))
    labels = [b.text for row in rows for b in row]
    assert "🔬 Расшифровать результаты" in labels
    assert "💬 Спросить про анализы" not in labels
    assert digest.CLUB_DEFAULT not in labels


def test_genetics_post_offers_the_explainer(settings, monkeypatch):
    import tree
    monkeypatch.setattr(tree, "all_trees",
                        lambda *a, **kw: _ready([("g", "t1", "Тема")]))
    rows = run(digest._genetics_rows(None))
    marks = [b.callback_data for row in rows for b in row
             if b.callback_data]
    assert "learn_g" in marks


def test_genetics_and_news_offer_the_very_same_button(settings, monkeypatch):
    """Подпись одна, а открывается то, о чём человек только что читал.

    Когда-то под новостями и под генетикой стояли две кнопки с
    одинаковой подписью и разным содержимым, и половину разборов
    читатель не находил никогда. Их свели в одну — и пришедший из поста
    про мутацию стал попадать в список, где между генетикой лежат
    экономика и книги. Подпись осталась общей, адрес стал своим.
    """
    import tree
    monkeypatch.setattr(tree, "all_trees",
                        lambda *a, **kw: _ready([("e", "t1", "Ставка")]))
    gen = run(digest._gen_row())
    eco = run(digest._eco_row())
    assert gen[0].text == eco[0].text == digest.LEARN_LABEL
    assert gen[0].callback_data == "learn_g", "под генами открылось не про гены"
    assert eco[0].callback_data == "learn_open"


def test_a_kind_list_does_not_leak_into_other_sections(settings):
    """Из списка тем по генетике не должно быть одного нажатия до
    экономики. Общий список остаётся доступен своей кнопкой в меню —
    но не изнутри раздела, открытого ради генов."""
    import tree
    data = {"trees": {"t1": {"title": "Носительство"}}}
    marks = [b.callback_data
             for row in tree._list_kb("g", data, False).inline_keyboard
             for b in row]
    assert "learn_open" not in marks
    assert marks == ["tre_g_t1_start", "go_home"]


def test_no_published_tree_means_no_explainer_button(settings, monkeypatch):
    """Кнопка в пустой разбор хуже отсутствующей: человек нажимает и
    попадает в никуда."""
    import tree
    monkeypatch.setattr(tree, "all_trees", lambda *a, **kw: _ready([]))
    rows = run(digest._genetics_rows(None))
    marks = [b.callback_data for row in rows for b in row
             if b.callback_data]
    assert "learn_open" not in marks


def _ready(value):
    async def done():
        return value
    return done()


# --- где это находится -------------------------------------------------
#
# У путешествий место и страна лежат отдельными полями базы, а в
# описание попадают не всегда: автор пишет, чем место хорошо, а не где
# оно. Заголовок в посте общий — «🌍 Путешествия», — и читатель видел
# рассказ, из которого нельзя узнать ни города, ни страны.

ЖИВЕРНИ = "Живерни · 🇫🇷 Франция"


def test_a_fresh_travel_post_says_where_it_is():
    assert digest._where_line("travel", ЖИВЕРНИ, False) == ЖИВЕРНИ


def test_a_repeat_adds_no_line_at_all():
    """Место уже стоит в заголовке-вопросе, а сам заголовок повтора — в
    два абзаца: страна следом повисала бы посреди вводной фразы."""
    assert digest._where_line("travel", ЖИВЕРНИ, True) == ""


def test_books_and_recipes_keep_their_own_first_line():
    """Там заголовок и есть первая строка текста — вынести её наверх
    значило бы задвоить."""
    assert digest._where_line("books", "Бен Хоровиц — Легко не будет", False) == ""
    assert digest._where_line("recipes", "Лазанья", False) == ""
    assert digest._where_line("genetics", "Что такое ген", False) == ""


def test_a_title_without_a_country_breaks_nothing():
    assert digest._where_line("travel", "Живерни", False) == "Живерни"
    assert digest._where_line("travel", "", False) == ""
    assert digest._where_line("travel", None, False) == ""


# --- ночная тишина -----------------------------------------------------
#
# Теннис идёт по всему миру, и снятие в Австралии приходится на три часа
# ночи по часам канала. Снятие Алекса Молчана упало в 7:34 — за двадцать
# минут до «Доброе утро», то есть открыло день вместо приветствия.

def _at(settings, monkeypatch, hour, morning_today=True):
    from datetime import datetime, timezone
    now = datetime(2026, 10, 9, hour, 0, tzinfo=timezone.utc)

    async def when():
        return now

    monkeypatch.setattr(digest, "_local_now", when)
    settings["digest_slot_morning"] = "2026-10-09" if morning_today else "2026-10-08"


def test_night_is_quiet(settings, monkeypatch):
    _at(settings, monkeypatch, 23)
    assert run(digest.night_hold()) is True


def test_small_hours_are_quiet(settings, monkeypatch):
    """Утро ещё не вышло — значит и событию рано."""
    _at(settings, monkeypatch, 3, morning_today=False)
    assert run(digest.night_hold()) is True


def test_just_before_the_morning_post_is_still_quiet(settings, monkeypatch):
    """Ровно тот случай: 7:34, до выпуска двадцать минут."""
    _at(settings, monkeypatch, 7, morning_today=False)
    assert run(digest.night_hold()) is True


def test_after_the_morning_post_events_go_out(settings, monkeypatch):
    _at(settings, monkeypatch, 9)
    assert run(digest.night_hold()) is False


def test_daytime_is_not_held(settings, monkeypatch):
    _at(settings, monkeypatch, 15)
    assert run(digest.night_hold()) is False


def test_the_evening_closes_again_even_after_a_published_morning(settings, monkeypatch):
    _at(settings, monkeypatch, 22)
    assert run(digest.night_hold()) is True


# --- служебные реплики модели в канал не идут -------------------------
#
# Промпт просит вернуть пустую строку, когда сказать нечего, и модель
# понимает это наоборот: пишет предложение о том, что информации нет.
# Так в рубрике «Неожиданность» вышло «В тексте нет информации об
# игроке, который недоиграл матч…».

СЛУЖЕБНЫЕ = [
    "В тексте нет информации об игроке, который недоиграл матч, снялся, "
    "был дисквалифицирован или пропускает турнир.",
    "В статье не содержится сведений об этом эпизоде.",
    "К сожалению, в предоставленном тексте нет нужных данных.",
    "Недостаточно информации для пересказа.",
    "Я не могу составить пересказ по этому тексту.",
    "Возвращаю пустую строку.",
]

НАСТОЯЩИЕ = [
    "Медведев снялся после второго сета.\nПричина не названа.",
    "Бублик разбил ракетку при счёте 3:5 и рассёк руку.\n"
    "Матч он всё равно доиграл и выиграл.",
    "Соболенко пропустит турнир из-за травмы плеча.",
]


@pytest.mark.parametrize("text", СЛУЖЕБНЫЕ)
def test_a_remark_about_the_source_never_reaches_the_channel(text):
    assert digest.is_meta(text) is True


@pytest.mark.parametrize("text", НАСТОЯЩИЕ)
def test_a_real_retelling_passes(text):
    assert digest.is_meta(text) is False


def test_an_unnamed_reason_is_not_a_service_remark():
    """«Причина не названа» — это сведение о событии, а не о тексте."""
    assert digest.is_meta("Причина снятия не названа.") is False


def test_empty_is_not_meta():
    assert digest.is_meta("") is False
    assert digest.is_meta(None) is False


# --- медицина своим слотом ---------------------------------------------

def test_медицина_не_едет_в_утреннем_выпуске():
    """Она выходила вторым постом следом за утром — то есть в 08:04,
    мимо сетки. В расписании её час стоял один, а в ленте она
    появлялась в другой, и пауза раздела её не останавливала."""
    import inspect
    body = inspect.getsource(digest._publish_slot)
    morning = body[body.index('if slot == "morning"'):body.index('if slot == "results"')]
    assert "_genetics_post" not in morning
    assert '("09:00", "genetics", None)' in inspect.getsource(digest)


def test_разбор_медицины_открывается_людям_сам():
    """Кнопка «Как это касается меня» под свежим постом вела в «разбор
    ещё собирается»: черновик ждал владелицу, а лента устаревала за
    сутки. Теперь он публикуется к самому выпуску, как экономический."""
    import inspect
    body = inspect.getsource(digest._publish_slot)
    gen = body[body.index('if slot == "genetics"'):]
    assert 'tree.build("g")' in gen and 'save_tree(fresh, "live", "g")' in gen


# --- длинная новость медицины под фото --------------------------------

def test_long_medicine_news_goes_out_in_two_messages():
    """22.12.2026: двенадцать новостей медицины в очереди, все длиннее
    подписи под фото на 55–761 знак — и раздел не вышел. Теперь фото
    уходит с началом текста, продолжение — вторым сообщением с кнопками."""
    paras = [f"Абзац {k}. " + ("Исследование показало важную вещь. " * 9).strip() for k in range(6)]
    body = "\n\n".join(paras)
    assert 1500 < len(body) < digest.MAX_MESSAGE
    built = ("Заголовок", body, "photo_id", None, "")
    assert digest.readiness("genetics", built) == ""
    assert "подписи под фотографией" in digest.readiness("books", built)   # книги по-прежнему ждут

    sent = []

    class Bot:
        async def send_photo(self, chat, photo, caption, **kw):
            sent.append(("photo", caption, kw.get("reply_markup")))
            return "msg"

        async def send_message(self, chat, text, **kw):
            sent.append(("text", text, kw.get("reply_markup")))

    run(digest._send(Bot(), 1, None, "⚕️ Новости медицины\n\n" + body, "photo_id", None, "KB"))
    (k1, cap, kb1), (k2, rest, kb2) = sent
    assert (k1, k2, kb1, kb2) == ("photo", "text", None, "KB")
    assert len(cap) <= digest.MAX_CAPTION and cap.endswith(".")       # оборвано по абзацу
    assert rest.startswith("Абзац") and cap + "\n\n" + rest == "⚕️ Новости медицины\n\n" + body
