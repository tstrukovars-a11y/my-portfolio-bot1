# «Расшифровать результаты»: что написано в бумаге из лаборатории.
#
# Здесь проверяется не качество ответа модели — его проверить нельзя, —
# а границы, в которых она работает: что отсекается, что не
# скачивается в состояние разговора, и где заканчивается разговор.
import inspect
import json

from conftest import run

import decode


class Photo:
    def __init__(self, file_id):
        self.file_id = file_id


class Doc:
    def __init__(self, file_id, mime):
        self.file_id = file_id
        self.mime_type = mime


class Msg:
    def __init__(self, photo=None, document=None, text=None):
        self.photo = [Photo("small"), Photo(photo)] if photo else None
        self.document = document
        self.text = text
        self.said = []
        self.markups = []

    async def answer(self, text="", **kw):
        self.said.append(text)
        self.markups.append(kw.get("reply_markup"))


class State:
    def __init__(self, data=None):
        self.data = dict(data or {})
        self.state = None

    async def set_state(self, s):
        self.state = s

    async def update_data(self, **kw):
        self.data.update(kw)

    async def get_data(self):
        return dict(self.data)

    async def clear(self):
        self.data, self.state = {}, None


# --- что берём в работу -----------------------------------------------

def test_берём_самый_крупный_размер_фотографии():
    """В мелком превью запись варианта не прочитать ни модели, ни
    человеку: c.5266dupC превращается в кашу."""
    assert decode._file_of(Msg(photo="big")) == ("big", "image/jpeg")


def test_pdf_и_картинка_файлом_подходят():
    assert decode._file_of(Msg(document=Doc("f", "application/pdf"))) \
        == ("f", "application/pdf")
    assert decode._file_of(Msg(document=Doc("f", "image/png"))) \
        == ("f", "image/png")


def test_чужой_файл_не_берём():
    file_id, _ = decode._file_of(Msg(document=Doc("f", "application/zip")))
    assert not file_id


def test_в_состоянии_лежат_номера_файлов_а_не_байты():
    """Состояние разговора хранится в базе строкой JSON. Байты туда не
    укладываются: запись падала бы молча, посреди обработчика, и
    человек не получал бы ни кнопки, ни ошибки."""
    body = inspect.getsource(decode.take_file)
    assert "bot.download" not in body
    assert "files.append([file_id, kind])" in body
    message, state = Msg(photo="big"), State()
    run(decode.take_file(message, state))
    assert state.data["files"] == [["big", "image/jpeg"]]
    assert json.dumps(state.data), "состояние должно укладываться в JSON"


def test_больше_шести_страниц_не_берём():
    state = State({"files": [["x", "image/jpeg"]] * decode.MAX_FILES})
    message = Msg(photo="ещё")
    run(decode.take_file(message, state))
    assert len(state.data["files"]) == decode.MAX_FILES
    assert "Прочитать" in message.said[0]


# --- границы разговора -------------------------------------------------

def test_на_вопрос_словами_не_отвечаем():
    """«А это опасно?» — вопрос про человека, а не про бумагу. Здесь
    его задать нельзя, и разговор из нескольких реплик неизбежно
    съехал бы именно туда."""
    message, state = Msg(text="а это опасно?"), State()
    run(decode.only_files(message, state))
    assert "документ" in message.said[0]


def test_команда_выпускает_из_разбора():
    """Человек передумал — держать его здесь силой незачем."""
    from aiogram.dispatcher.event.bases import SkipHandler
    import pytest

    message, state = Msg(text="/меню"), State({"files": [["x", "i"]]})
    with pytest.raises(SkipHandler):
        run(decode.only_files(message, state))
    assert state.data == {}


def test_второго_вопроса_не_будет():
    """Состояние снимается до ответа, а не после: разбор идёт полминуты,
    и всё присланное за это время иначе легло бы в ту же пачку."""
    body = inspect.getsource(decode.do_read)
    assert body.index("state.clear()") < body.index("await read(files, bot)")


# --- что говорим ------------------------------------------------------

def test_в_промпте_стоят_запреты():
    """Главное в этом разделе — не что модель умеет, а чего ей
    нельзя."""
    for forbidden in ("не ставь диагноз", "не оценивай риск",
                      "не советуй сдавать анализы", "не додумывай"):
        assert forbidden in decode.PROMPT, forbidden


def test_чужая_бумага_отсекается_целиком():
    """Биохимия, УЗИ, снимок — чужая область. Объяснять их словами
    врача-генетика значит выдавать уверенность, которой здесь нет."""
    assert "не объясняй ничего, даже частично" in decode.PROMPT
    text = decode.NOT_GENETIC.format(what="общий анализ крови")
    assert "не генетическое исследование" in text


def test_под_ответом_сказано_чем_он_не_является():
    assert "не заключение врача" in decode.TAIL


def test_после_ответа_ведём_к_людям(settings):
    """Вопросов здесь больше не задают — значит надо сказать, где их
    задают."""
    settings["ref_genetics"] = "https://t.me/akcent_genetics"
    markup = run(decode.after_kb())
    labels = [b.text for row in markup.inline_keyboard for b in row]
    assert any("Мини-курс" in x for x in labels)
    assert any("врача" in x for x in labels)


def test_без_ссылки_на_курс_кнопки_нет(settings):
    markup = run(decode.after_kb())
    labels = [b.text for row in markup.inline_keyboard for b in row]
    assert not any("Мини-курс" in x for x in labels)


def test_кнопка_не_тянет_за_собой_визитку():
    assert "SkipHandler" not in inspect.getsource(decode.start_deeplink)
