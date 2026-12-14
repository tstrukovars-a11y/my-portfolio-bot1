# Личная подборка: ленты канала, просеянные под одного человека.
#
# Три новостных ленты в день по три-четыре строки, и выбирает их
# редактор — то, что важно вообще. Строка про BRCA или про ключевую
# ставку проходит мимо того, кто её ждёт, через день.
import json

from conftest import run

import markers


class Bot:
    def __init__(self, closed=False):
        self.sent = []
        self.closed = closed

    async def send_message(self, chat, text, **kw):
        if self.closed:
            raise RuntimeError("bot can't initiate conversation with a user")
        self.sent.append({"chat": chat, "text": text})


def people(monkeypatch, settings):
    """Список меток берётся из тех же настроек, что их и хранят."""
    async def like(prefix):
        return [(k, v) for k, v in settings.items()
                if k.startswith(prefix) and v]
    import database
    monkeypatch.setattr(database, "settings_like", like)


LINE_BRCA = ("• [Study links BRCA2 variant to earlier onset]"
             "(https://example.com/a)")
LINE_RATE = "• [ЦБ оставил ключевую ставку без изменений](https://example.com/b)"
LINE_DULL = "• [Погода в выходные снова испортится](https://example.com/c)"


# --- что считается находкой -------------------------------------------

def test_своё_слово_ловится_частью_и_без_регистра():
    assert markers.hits(LINE_BRCA, ["brca"]) == ["brca"]
    assert markers.hits(LINE_RATE, ["ключевая ставка"]) == ["ключевая ставка"]
    assert markers.hits(LINE_DULL, ["brca", "ставка"]) == []


def test_адрес_ссылки_не_ищем():
    """Иначе метка «example» ловила бы каждую строку подряд: адрес в
    заголовке не виден, и человек не поймёт, за что ему это прислали."""
    assert markers.hits(LINE_BRCA, ["example.com"]) == []


def test_мутация_ловится_по_форме_записи():
    """5382insC, 185delAG, 6174delT устроены одинаково, и таких
    вариантов сотни — перечислить их списком нельзя."""
    line = "• [Новый случай 5382insC в семье](https://example.com/d)"
    assert markers.hits(line, []) == ["5382insC"]


def test_одна_находка_а_не_две():
    """«BRCA» и «BRCA1» в одном заголовке — для человека одно."""
    line = "• [BRCA1 and BRCA testing](https://example.com/e)"
    assert markers.hits(line, ["BRCA", "BRCA1"]) == ["BRCA"]


def test_тема_это_пачка_слов():
    data = {"words": [], "topics": ["onco"]}
    assert "BRCA" in markers.watch_words(data)
    assert markers.hits(LINE_BRCA, markers.watch_words(data))


# --- хранение ---------------------------------------------------------

def test_метки_переживают_перезапуск(settings):
    run(markers.save(7, {"words": ["BRCA"], "topics": ["rate"]}))
    assert run(markers.marks(7)) == {"words": ["BRCA"], "topics": ["rate"]}


def test_мусор_в_настройке_не_роняет_экран(settings):
    settings["marks_7"] = "{не json"
    assert run(markers.marks(7)) == {"words": [], "topics": []}


def test_несуществующая_тема_отбрасывается(settings):
    settings["marks_7"] = json.dumps({"words": [], "topics": ["нетакой"]})
    assert run(markers.marks(7))["topics"] == []


# --- просев -----------------------------------------------------------

def test_приходит_только_отмеченное(monkeypatch, settings):
    people(monkeypatch, settings)
    run(markers.save(7, {"words": ["BRCA"], "topics": []}))
    bot = Bot()
    assert run(markers.sweep(bot, "утренние новости",
                             [LINE_BRCA, LINE_RATE, LINE_DULL])) == 1
    text = bot.sent[0]["text"]
    assert "BRCA2 variant" in text
    assert "ключевую ставку" not in text and "Погода" not in text


def test_о_заголовке_пишут_один_раз(monkeypatch, settings):
    """Повторять о том же — быстрый способ научить человека не
    открывать переписку с ботом."""
    people(monkeypatch, settings)
    run(markers.save(7, {"words": ["BRCA"], "topics": []}))
    bot = Bot()
    run(markers.sweep(bot, "утро", [LINE_BRCA]))
    run(markers.sweep(bot, "медицина", [LINE_BRCA]))
    assert len(bot.sent) == 1


def test_примета_заголовка_не_зависит_от_запуска():
    """hash() солится при каждом старте: после перезапуска вчерашние
    заголовки выглядели бы новыми и пришли бы второй раз."""
    import subprocess
    import sys
    code = ("import sys; sys.path.insert(0, '.'); import markers; "
            f"print(markers._mark_id({LINE_BRCA!r}))")
    runs = {subprocess.run([sys.executable, "-c", code], capture_output=True,
                           text=True, cwd=".").stdout.strip()
            for _ in range(2)}
    assert len(runs) == 1 and runs != {""}


def test_без_меток_никому_не_пишем(monkeypatch, settings):
    people(monkeypatch, settings)
    bot = Bot()
    assert run(markers.sweep(bot, "утро", [LINE_BRCA])) == 0


def test_заблокировавшему_бота_метки_снимаем(monkeypatch, settings):
    """Повторять некому, а очередь он засоряет каждый день."""
    from aiogram.exceptions import TelegramForbiddenError

    people(monkeypatch, settings)
    run(markers.save(7, {"words": ["BRCA"], "topics": []}))

    class Blocked(Bot):
        async def send_message(self, chat, text, **kw):
            raise TelegramForbiddenError(method=None, message="blocked")

    run(markers.sweep(Blocked(), "утро", [LINE_BRCA]))
    assert settings["marks_7"] == ""


def test_просеиваем_заголовки_а_не_сводку():
    """В сводке слово «ставка» встречается почти всегда, и письмо
    приходило бы каждый день об одном и том же абзаце."""
    post = ("ЦБ сохранил ставку, рынок отреагировал спокойно.\n\n"
            "*Подробности:*\n" + LINE_RATE)
    assert markers.headlines(post) == [LINE_RATE]


def test_подборка_не_роняет_выпуск(monkeypatch):
    """Канал важнее добавки: сломанная база меток не должна отменять
    утро."""
    import database

    async def broken(prefix):
        raise RuntimeError("база недоступна")

    monkeypatch.setattr(database, "settings_like", broken)
    assert run(markers.sweep(Bot(), "утро", [LINE_BRCA])) == 0


# --- вход -------------------------------------------------------------

def test_кнопка_стоит_под_утренним_выпуском():
    import inspect
    import digest
    body = inspect.getsource(digest._publish_slot)
    morning = body[body.index('if slot == "morning"'):]
    assert "_marks_row()" in morning
    assert "start=metki" in inspect.getsource(digest._marks_row)


def test_кнопка_не_тянет_за_собой_визитку():
    """Человек шёл за одним экраном, а получал панель меню поверх
    него — как это было с кнопкой погоды."""
    import inspect
    body = inspect.getsource(markers.start_markers)
    assert "SkipHandler" not in body


def test_русское_слово_ловится_в_любой_форме():
    """Человек пишет «ключевая ставка», а в заголовке стоит «ключевую
    ставку»: простым вхождением строки это не ловится вовсе, и метка
    молчала бы навсегда."""
    assert markers.hits(LINE_RATE, ["ключевая ставка"])
    assert markers.hits("• [Мутациями в гене объяснили](https://e.com/f)",
                        ["мутация"])
    assert markers.hits("• [Жители Израиля вышли](https://e.com/g)",
                        ["Израиль"])
