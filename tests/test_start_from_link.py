"""Переход из канала не показывает визитку.

Человек нажал в канале «Найти книгу» — и получил поверх ответа логотип,
выбор языка и меню из десяти разделов. Визитка — только на голый /start.
"""
import asyncio
import types

import common


class Msg:
    def __init__(self, text):
        self.text = text
        self.from_user = types.SimpleNamespace(id=7)
        self.photos, self.texts = [], []

    async def answer_photo(self, photo=None, caption="", **k):
        self.photos.append(caption)

    async def answer(self, text, **k):
        self.texts.append(text)


class State:
    async def clear(self): pass
    async def update_data(self, **k): pass


def run(text, monkeypatch, lang=None):
    saved = {}

    async def get_lang(uid): return lang
    async def set_lang(uid, value): saved["lang"] = value
    async def log(*a): pass
    async def subscribed(bot, uid): return True

    monkeypatch.setattr(common.database, "get_user_language", get_lang)
    monkeypatch.setattr(common.database, "set_user_language", set_lang)
    monkeypatch.setattr(common.database, "log_action", log)
    monkeypatch.setattr(common, "check_channel_subscriptions", subscribed)
    m = Msg(text)
    asyncio.run(common.cmd_start(m, State(), bot=None))
    return m, saved


def test_голый_старт_показывает_визитку(monkeypatch):
    m, _ = run("/start", monkeypatch)
    assert m.photos and "выберите язык" in m.photos[0]


def test_ссылка_из_канала_без_визитки(monkeypatch):
    m, saved = run("/start books", monkeypatch)
    assert not m.photos
    assert m.texts == ["Вы пришли по ссылке — вот она:"]
    assert saved == {"lang": "ru"}


def test_язык_уже_выбран_не_трогаем(monkeypatch):
    _, saved = run("/start travel", monkeypatch, lang="fr")
    assert saved == {}


def test_обработчик_уже_ответил_ничего_не_дописываем(monkeypatch):
    m, _ = run("/start findbook", monkeypatch)
    assert not m.photos and not m.texts


def test_битая_ссылка_одной_строкой(monkeypatch):
    m, _ = run("/start nonsense", monkeypatch)
    assert not m.photos and "устарела" in m.texts[0]
