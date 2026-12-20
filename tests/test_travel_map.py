"""Карта мест: кнопка под постом, личная карта, рассказы читателей в канал.

Главное, что здесь держится:
- под постом в канале только ссылки — нажатие одного ничего не меняет у
  остальных (правило 1 CLAUDE.md);
- карта открывается только из Телеграма: чужую по номеру не откроешь;
- в канал попадает только то, что одобрила владелица, и имя автора —
  только если он сам его разрешил.
"""
import asyncio
import json
import types

import public
import travel_map as T


def run(coro):
    return asyncio.run(coro)


def test_кнопка_на_карте_с_точкой_и_без(monkeypatch):
    async def point(pid, country, place):
        return (59.94, 30.31) if pid == 1 else None

    async def setting(key):
        return "akcent_bot" if key == "bot_username" else None

    monkeypatch.setattr(T, "place_point", point)
    monkeypatch.setattr(T.database, "get_setting", setting)
    row = run(T.post_row(1, "Россия", "Санкт-Петербург"))
    assert row[0].text == "🗺 На карте"
    assert "pt=30.310000,59.940000" in row[0].url
    assert row[1].url == "https://t.me/akcent_bot?start=mymap"
    row = run(T.post_row(2, "Франция", "Живерни"))
    assert "text=" in row[0].url and "%D0%96" in row[0].url      # поиск по «Живерни, Франция»
    # под постом в канале — только ссылки, никаких кнопок с обработчиком
    assert all(b.url and not b.callback_data for b in row)


def test_рассказ_с_именем_и_без():
    p = {"name": "Мыс Фиолент", "story": "Спуск к морю — 800 ступеней <и> ни одной лавки.",
         "share": "name", "author": "Анна"}
    text = T.channel_text(p)
    assert "📍 Мыс Фиолент" in text and "— Анна" in text and "&lt;и&gt;" in text
    p["share"] = "anon"
    assert "Анна" not in T.channel_text(p)


def test_карта_без_подписи_телеграма_не_открывается():
    code, body = run(T.handle_api(json.dumps({"initData": "user=%7B%22id%22%3A7%7D&hash=00"}).encode()))
    assert code == 403
    code, _ = run(T.handle_api(b"not json"))
    assert code == 400


def test_отбор_только_у_владелицы(monkeypatch):
    called = []

    async def get_place(pid):
        called.append(pid)
        return None

    class Call:
        data = "tmod_ok_5"
        from_user = types.SimpleNamespace(id=12345)
        answered = []

        async def answer(self, *a, **k):
            self.answered.append(a)

    monkeypatch.setattr(T, "get_place", get_place)
    monkeypatch.setattr(T.config, "is_admin", lambda uid: False)
    run(T.moderate(Call(), bot=None))
    assert called == []      # не владелица — даже не смотрим, что за место


def test_кнопки_карты_не_открыты_в_общем_чате():
    for data in ("tmap_open", "tmap_add", "tmap_share_name", "tmod_ok_1", "tmap_del_3"):
        assert not data.startswith(public.PUBLIC_OK)


def test_подписи_кнопок_в_пределах_телеграма():
    for data in ("tmap_skip_story", "tmap_share_anon", "tmap_one_2147483647",
                 "tmap_del_2147483647", "tmod_ok_2147483647"):
        assert len(data.encode()) <= 64
