# Язык без языка-прокладки.
#
# Главное правило модуля проверяется здесь механически: в карточках не
# должно быть ни одной русской буквы. Перевод незаметно возвращается —
# одна «подсказка в скобках», и через месяц это уже учебник с русским.
import json
import re
from pathlib import Path

import pytest

from conftest import run

import lang

CYRILLIC = re.compile(r"[а-яёА-ЯЁ]")
DATA = Path(__file__).resolve().parent.parent / "data" / "lang.json"


def all_cards():
    for code, data in lang.content().items():
        for topic in data["topics"].values():
            for card in topic["cards"]:
                yield code, card


def raw() -> dict:
    return json.loads(DATA.read_text(encoding="utf-8"))


def test_file_is_valid_json():
    raw()


def test_three_languages_are_there():
    assert set(lang.content()) == {"fr", "he", "en"}


@pytest.mark.parametrize("code,card", list(all_cards()),
                         ids=lambda v: v if isinstance(v, str) else v["id"])
def test_no_russian_in_cards(code, card):
    text = card["word"] + " ".join(
        line["q"] + line["a"] for line in card["lines"])
    assert not CYRILLIC.search(text), f"{card['id']}: {text}"


def test_no_russian_in_dialogs():
    for data in lang.content().values():
        for topic in data["topics"].values():
            for turn in topic.get("dialog", {}).get("turns", []):
                assert not CYRILLIC.search(turn["text"]), turn["text"]


@pytest.mark.parametrize("code,card", list(all_cards()),
                         ids=lambda v: v if isinstance(v, str) else v["id"])
def test_every_card_shows_something(code, card):
    """Значение несёт картинка — без неё карточка непонятна."""
    assert card["emoji"].strip()
    assert card["word"].strip()
    assert card["lines"] and card["lines"][0]["q"] and card["lines"][0]["a"]


def test_card_ids_are_unique():
    ids = [card["id"] for _, card in all_cards()]
    assert len(ids) == len(set(ids))


# --- урок -------------------------------------------------------------

def test_new_cards_come_before_seen_ones():
    """Повторение не должно вытеснять новое, иначе урок стоит на месте."""
    cards = lang.cards_of("fr", "ecole")
    known = {cards[0]["id"], cards[1]["id"]}
    tasks = lang.build("fr", "ecole", known)
    first = [t["card"]["id"] for t in tasks[:len(cards) - len(known)]]
    assert not (set(first) & known)


def test_lesson_is_not_endless():
    assert len(lang.build("fr", "ecole", set())) <= lang.LESSON


def test_both_kinds_of_task_appear():
    """Узнать на слух и ответить на слух — оба задания в одном уроке.

    Только узнавание — и человек понимает, но молчит; только ответы — и
    он отвечает наугад, не расслышав вопроса.
    """
    kinds = {t["kind"] for t in lang.build("fr", "ecole", set(), level=2)}
    assert kinds == {"hear", "reply"}


def test_options_contain_the_right_answer_once():
    card = lang.cards_of("fr", "ecole")[0]
    for kind in ("say", "show"):
        items = lang.options("fr", card, kind)
        assert len(items) == 4
        assert sum(1 for _, cid in items if cid == card["id"]) == 1


def test_wrong_options_come_from_other_topics_too():
    """Выбор из пяти знакомых слов превращается в угадайку."""
    seen = set()
    card = lang.cards_of("fr", "ecole")[0]
    for _ in range(40):
        seen.update(cid for _, cid in lang.options("fr", card, "say"))
    assert any(cid.startswith("fr.cafe") or cid in
               {c["id"] for c in lang.cards_of("fr", "cafe")} for cid in seen)


def test_question_shows_picture_for_say_and_word_for_show():
    card = lang.cards_of("fr", "ecole")[0]
    assert card["emoji"] in lang.question("fr", {"card": card, "kind": "say"})
    assert card["word"] in lang.question("fr", {"card": card, "kind": "show"})


def test_unknown_topic_gives_no_lesson():
    assert lang.build("fr", "нет-такой-темы", set()) == []


# --- звук -------------------------------------------------------------
#
# Слушать важнее, чем читать: кривой перевод на бумаге понятен, речь на
# слух — нет. Поэтому проверяем, что озвучено то, что нужно слышать.

AUDIO = Path(__file__).resolve().parent.parent / "data" / "audio"


def test_audio_is_shipped_with_the_code():
    """Синтезировать на сервере нечем — файлы едут в репозитории."""
    assert (AUDIO / "he").is_dir()
    assert list((AUDIO / "he").glob("*.m4a"))


@pytest.mark.parametrize("code", ["he", "fr", "en"])
def test_every_word_has_a_voice(code):
    missing = [card["word"] for c, card in all_cards() if c == code
               and not lang.audio_path(code, card["word"])]
    assert not missing, f"без звука: {missing}"


def test_unknown_text_has_no_file():
    assert lang.audio_path("he", "такого текста нет") is None


def test_file_name_hides_the_phrase():
    """Имя файла видно в проигрывателе — фразу нужно узнать ухом."""
    path = lang.audio_path("he", "מרפאה")
    assert path and "מרפאה" not in path


def test_listening_comes_first():
    """Пока у фразы есть звук, читать её незачем."""
    kinds = {t["kind"] for t in lang.build("he", "mirpaa", set(), level=2)}
    assert kinds <= {"hear", "reply"}


def test_sound_matches_the_task():
    card = lang.cards_of("he", "mirpaa")[0]
    assert lang.sound("he", {"card": card, "kind": "hear"}) \
        == lang.audio_path("he", card["word"])
    assert lang.sound("he", {"card": card, "kind": "reply"}) \
        == lang.audio_path("he", card["lines"][0]["q"])
    assert lang.sound("he", {"card": card, "kind": "say"}) is None


def make_audio():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "make_audio", Path(__file__).resolve().parent.parent / "tools" / "make_audio.py")
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    return tool


def test_generator_and_bot_agree_on_names():
    """Разойдутся имена — звук молча перестанет находиться."""
    tool = make_audio()
    assert tool.digest is lang.digest
    text = "מרפאה"
    assert lang.audio_path("he", text).endswith(lang.digest(text) + ".m4a")


def test_every_engine_is_callable():
    """Движок выбирается ключом из командной строки — опечатка в таблице
    вылезла бы только в момент озвучки, посреди списка фраз."""
    tool = make_audio()
    assert set(tool.ENGINES) == {"say", "eleven", "azure", "google"}
    assert all(callable(f) for f in tool.ENGINES.values())


def test_pronunciation_override_does_not_rename_the_file():
    """Огласовки меняют чтение, а не то, что показано на экране."""
    text = "מרפאה"
    before = lang.digest(text)
    voice = lang.content()["he"].setdefault("voice", {})
    was = voice.get(text)
    voice[text] = "מִרְפָּאָה"
    try:
        assert lang.spoken("he", text) == "מִרְפָּאָה"
        assert lang.digest(text) == before
    finally:
        # Словарь у модуля один на все тесты: убрать чужую запись — значит
        # незаметно сломать соседний тест.
        if was is None:
            voice.pop(text, None)
        else:
            voice[text] = was


def test_pronunciation_overrides_point_at_real_phrases():
    """Опечатка в ключе тихо ничего не исправит — и это не заметно."""
    said = {(code, text) for code, text in make_audio().phrases(raw())}
    for code, language in raw()["languages"].items():
        for text in (language.get("voice") or {}):
            assert (code, text) in said, f"{code}: {text} нигде не звучит"


def test_nikud_only_adds_marks():
    """Огласовки добавляют знаки чтения, но не меняют слов.

    Огласовщик ошибается и иногда возвращает не то слово — тогда в уроке
    зазвучит одно, а на экране появится другое, и человек выучит ошибку.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "nikud", Path(__file__).resolve().parent.parent / "tools" / "nikud.py")
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)

    for code, language in raw()["languages"].items():
        for text, said in (language.get("voice") or {}).items():
            assert tool.bare(said) == text, f"{said} читается не как {text}"


def test_hebrew_is_spelled_out_for_the_voice():
    """Без огласовок синтезатор гадает — и слышно, что он угадал не то."""
    voice = raw()["languages"]["he"].get("voice") or {}
    assert len(voice) > 20, "иврит снова остался без огласовок"


def test_language_lives_with_travel():
    """Язык на слух нужен не для развития, а в чужой стране — и искать
    его будут там же, где путешествия."""
    import inline_kb

    travel = [b.callback_data for row in
              inline_kb.get_travel_main_menu("ru").inline_keyboard for b in row]
    assert "lang_open" in travel


def test_language_screen_is_not_a_dead_end():
    assert any(b.callback_data == "go_home"
               for row in lang._langs_kb().inline_keyboard for b in row)


# --- в поездке --------------------------------------------------------
#
# Темы первого набора — про жизнь на месте: школа, поликлиника, врач,
# больничная касса. Едущему нужно другое, а приходит он в тот же экран
# из «Путешествий».

ROAD = {"fr": ("aeroport", "hotel", "route", "achats"),
        "en": ("airport", "hotel", "around", "paying"),
        "he": ("sdeteufa", "malon", "derech", "kniyot")}


@pytest.mark.parametrize("code", sorted(ROAD))
def test_road_topics_exist_in_every_language(code):
    """Один язык без дорожных тем — и человек, собравшийся именно туда,
    упирается в поликлинику."""
    topics = lang.content()[code]["topics"]
    missing = [k for k in ROAD[code] if k not in topics]
    assert not missing, missing


@pytest.mark.parametrize("code", sorted(ROAD))
def test_free_sample_works_for_a_traveller(code):
    """Бесплатная тема — витрина. Из «Путешествий» ею не может быть
    школа: человек пришёл не за ней и до покупки не дойдёт."""
    free = lang.free_topics(code)
    assert any(k in free for k in ROAD[code]), free


@pytest.mark.parametrize("code", sorted(ROAD))
def test_new_topics_do_not_close_the_old_free_one(code):
    """Бесплатных тем прибавилось — значит, флагом, а не перестановкой.
    Перестановка закрыла бы тему, которая у человека уже была открыта."""
    first = list(lang.content()[code]["topics"])[0]
    assert first in lang.free_topics(code)


@pytest.mark.parametrize("code", sorted(ROAD))
def test_road_topics_are_heard_not_read(code):
    """Правило модуля то же: сначала слышно. Тема без звука — это
    карточки, которые урок молча выбросит."""
    for key in ROAD[code]:
        for card in lang.content()[code]["topics"][key]["cards"]:
            assert lang.audio_path(code, card["word"]), \
                f"{code}/{key}: {card['word']} без звука"


# --- ступени ----------------------------------------------------------
#
# Уровень определяет не сложность слов, а то, на что человек опирается:
# на картинку, на вопрос или ни на что. Проверяем, что ступени и правда
# разные, — иначе тест на входе показывает цифру и ничего не меняет.

@pytest.mark.parametrize("code", ["he", "fr", "en"])
def test_first_level_leans_on_pictures(code):
    kinds = {t["kind"] for t in lang.build(code, list(
        lang.content()[code]["topics"])[0], set(), level=1)}
    assert kinds == {"hear"}


@pytest.mark.parametrize("code", ["he", "fr", "en"])
def test_top_level_drops_the_pictures(code):
    kinds = {t["kind"] for t in lang.build(code, list(
        lang.content()[code]["topics"])[0], set(), level=3)}
    assert "hear" not in kinds


def test_levels_differ_from_each_other():
    topic = list(lang.content()["he"]["topics"])[0]
    made = [tuple(t["kind"] for t in lang.build("he", topic, set(), lvl))
            for lvl in (1, 2, 3)]
    assert len(set(made)) == 3, "ступени дают одинаковые уроки"


# --- входной тест -----------------------------------------------------

@pytest.mark.parametrize("code", ["he", "fr", "en"])
def test_exam_climbs_all_three_steps(code):
    """Тест из одних слов покажет всем первый уровень."""
    tiers = [t["tier"] for t in lang.exam(code)]
    assert set(tiers) == {1, 2, 3}
    assert tiers == sorted(tiers), "ступени идут не по порядку"


@pytest.mark.parametrize("code", ["he", "fr", "en"])
def test_exam_only_asks_what_can_be_heard(code):
    for item in lang.exam(code):
        if item["kind"] == "turn":
            assert lang.audio_path(code, item["phrase"])
        else:
            card = next(c for c in lang.all_cards(code) if c["id"] == item["id"])
            text = card["word"] if item["kind"] == "hear" else card["lines"][0]["q"]
            assert lang.audio_path(code, text)


def test_turn_options_have_one_right_answer():
    items = lang.turn_options("he", "בסדר.")
    assert len(items) == 4
    assert sum(1 for _, mark in items if mark == "1") == 1


def test_level_is_the_highest_step_taken():
    assert lang.level_of([(1, True), (1, True), (2, False), (2, True)]) == 2
    assert lang.level_of([(1, True), (2, True), (3, True)]) == 3
    assert lang.level_of([(1, False), (1, False)]) == 1


def test_one_hit_is_enough_for_the_step():
    """Требовать оба ответа — ронять человека на ступень за одну помарку."""
    assert lang.level_of([(1, True), (1, False), (2, True), (2, False)]) == 2


def test_failed_step_ends_the_exam():
    """Дальше только сложнее — добивать незачем."""
    assert lang.exam_over([(1, False), (1, False)], 1)
    assert not lang.exam_over([(1, False)], 1)
    assert not lang.exam_over([(1, True), (1, False)], 1)


# --- помощник в звонке -------------------------------------------------

def test_call_helper_needs_a_public_address(monkeypatch):
    monkeypatch.delenv("RENDER_EXTERNAL_URL", raising=False)
    assert lang.call_url() == ""
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://bot.example.com/")
    assert lang.call_url() == "https://bot.example.com/call"


def test_call_helper_is_not_offered_over_http(monkeypatch):
    """Микрофон браузер даёт только на https — ссылка вела бы в тупик."""
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "http://localhost:8080")
    assert lang.call_url() == ""


def test_call_helper_hangs_on_hebrew_only(monkeypatch):
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://bot.example.com")
    he = [b.url for row in lang._topics_kb("he").inline_keyboard for b in row]
    fr = [b.url for row in lang._topics_kb("fr").inline_keyboard for b in row]
    assert any(u and u.endswith("/call") for u in he)
    assert not any(u and u.endswith("/call") for u in fr)


def test_call_page_speaks_and_listens_in_the_same_language():
    """Слушать на одном языке и говорить на другом — обычная ошибка при
    добавлении второго языка, и заметна она только на живом звонке."""
    page = (Path(__file__).resolve().parent.parent / "call.html").read_text(
        encoding="utf-8")
    assert "recogniser.lang = LANGS[talk].code" in page
    assert "utter.lang = LANGS[talk].code" in page
    assert "הקישו" in page, "цифру из ивритского меню взять нечем"
    assert '"press"' in page, "цифру из английского меню взять нечем"


def test_call_card_explains_itself_to_a_stranger():
    """Карточку перешлют человеку, который про бота ничего не знает."""
    card = lang.CALL_CARD.format(url="https://x/call")
    for word in ("иврит", "громкую связь", "Chrome"):
        assert word in card, word


def test_call_page_warns_when_it_cannot_listen():
    """Молчащая страница выглядит сломанной, хотя половина работает."""
    page = (Path(__file__).resolve().parent.parent / "call.html").read_text(
        encoding="utf-8")
    assert "noEars" in page
    assert "ограничение браузера" in page


def test_call_helper_is_in_travel_menu():
    """Чужой язык в трубке начинается там же, где кончается своя страна."""
    import inline_kb

    data = [b.callback_data for row in
            inline_kb.get_travel_main_menu("ru").inline_keyboard for b in row]
    assert "lang_call" in data


def test_call_card_says_two_devices_are_needed():
    """На одном телефоне не выйдет, и узнать это надо до звонка."""
    card = lang.CALL_CARD.format(url="https://x/call")
    assert "два устройства" in card
    assert "громкую связь" in card


def test_call_page_speaks_three_languages():
    page = (Path(__file__).resolve().parent.parent / "call.html").read_text(
        encoding="utf-8")
    for code in ("he-IL", "en-US", "fr-FR"):
        assert code in page, code


def test_call_page_covers_more_than_medicine():
    page = (Path(__file__).resolve().parent.parent / "call.html").read_text(
        encoding="utf-8")
    for scene in ("Клиника", "Банк", "Жильё", "доставка"):
        assert scene in page, scene
