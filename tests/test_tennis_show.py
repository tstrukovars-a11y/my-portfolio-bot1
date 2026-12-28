# Выставочные матчи: их нет в источнике туров, владелица вписывает строкой.
from datetime import datetime

from conftest import run

import config
import database
import digest
import public
import tennis_alerts
import tennis_show

NOW = datetime(2026, 12, 28, 22, 0)
LINE = "/матч 03.01 14:00 | Соболенко — Андреева | The Six | Okko"


def test_строка_разбирается_и_январь_это_следующий_год():
    match = tennis_show.parse(LINE, NOW)
    assert match["local"] == datetime(2027, 1, 3, 14, 0)
    assert (match["players"], match["event"], match["watch"]) == (
        "Соболенко — Андреева", "The Six", "Okko")


def test_турнир_и_где_смотреть_можно_не_писать():
    match = tennis_show.parse("/матч 29.12 9:30 | Соболенко — Андреева", NOW)
    assert match["local"] == datetime(2026, 12, 29, 9, 30)
    assert match["event"] == "" and match["watch"] == ""


def test_прошедшее_и_непонятное_не_принимаются():
    assert "прошло" in tennis_show.parse("/матч 27.12 10:00 | А — Б", NOW)
    assert "дату" in tennis_show.parse("/матч завтра | А — Б", NOW)
    assert tennis_show.parse("/матч", NOW) == tennis_show.HELP


def test_ссылка_становится_кнопкой_а_название_текстом():
    match = tennis_show.parse(LINE, NOW)
    text = tennis_show.post_text(match, match["local"], 10)
    assert "Okko" in text and "03.01 в 14:00" in text and "за 10 минут" in text
    match["watch"] = "https://example.com/live"
    keys = tennis_show.post_keyboard(match, 7).inline_keyboard
    assert keys[0][0].callback_data == "tshow_7" and keys[1][0].url == match["watch"]
    assert "example.com" not in tennis_show.post_text(match, match["local"], 10)


def test_в_канале_работает_только_колокольчик():
    assert public.allowed("tshow_7")
    assert not public.allowed("shw_ok_7") and not public.allowed("shw_no_7")


class _Call:
    def __init__(self, data):
        self.data = data
        self.from_user = type("U", (), {"id": 1})()
        self.answers = []
        self.message = self

    async def answer(self, text="", **kw):
        self.answers.append(text)

    async def edit_reply_markup(self, **kw):
        pass


def test_двойное_нажатие_в_канал_не_выпускает_два_поста(monkeypatch):
    posted, sent = [], []
    match = {"players": "А — Б", "event": "", "watch": "",
             "starts_at": datetime(2027, 1, 3, 12, 0)}

    async def claim(show_id):
        if posted:
            return None
        posted.append(show_id)
        return match

    async def target():
        return -100, None

    async def zero():
        return tennis_show.timedelta(0)

    async def lead():
        return 10

    async def subscribers(*a):
        pass

    class Bot:
        async def send_message(self, chat, text, **kw):
            sent.append(chat)

    monkeypatch.setattr(config, "is_admin", lambda uid: True)
    monkeypatch.setattr(database, "claim_show_match", claim)
    monkeypatch.setattr(digest, "_target", target)
    monkeypatch.setattr(tennis_alerts, "_shift", zero)
    monkeypatch.setattr(tennis_alerts, "_lead", lead)
    monkeypatch.setattr(tennis_alerts, "_to_subscribers", subscribers)
    first, second = _Call("shw_ok_7"), _Call("shw_ok_7")
    run(tennis_show.decide(first, Bot()))
    run(tennis_show.decide(second, Bot()))
    assert sent == [-100] and "уже" in second.answers[0]
