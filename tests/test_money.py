"""«💸 Мои деньги»: фразы владелицы → траты, планы и напоминания.

Владелица, 21.12.2026: «10 число я пишу заплатить за квартиру 40 тысяч.
планировщик должен считать предстоящие расходы. и после даты спрашивать
в следующем месяце закладываем кварплату» … «сходила в магазин пишу
купила одежду столько» … «оплатила за массаж столько. запланировать на
сл пятницу повтор массажа».
"""
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import config
import money as M
from conftest import run

TODAY = date(2026, 12, 21)   # понедельник


def one(text):
    return [(i["kind"], i["title"], i["category"], i["amount"], i["currency"],
             i["on_date"], i["repeat"]) for i in M.parse_entry(text, TODAY)]


def test_фразы_владелицы():
    assert one("купила продукты 3500") == [
        ("fact", "Продукты", "Еда", 3500, "RUB", TODAY, None)]
    # 10-е уже прошло — значит, 10 января
    assert one("10 числа заплатить за квартиру 40 тысяч") == [
        ("plan", "Квартира", "Жильё", 40000, "RUB", date(2027, 1, 10), None)]
    assert one("оплатила массаж 4000, повтор в след пятницу") == [
        ("fact", "Массаж", "Здоровье и красота", 4000, "RUB", TODAY, None),
        ("plan", "Массаж", "Здоровье и красота", 4000, "RUB", date(2026, 12, 25), None)]
    assert one("оплатила массаж 4000 на сл. пятницу запланировать повтор")[1][0] == "plan"
    assert one("оплата кредита 15000. запланировать в следующем месяце на 15 число "
               "такую же сумму") == [
        ("fact", "Кредит", "Кредиты", 15000, "RUB", TODAY, None),
        ("plan", "Кредит", "Кредиты", 15000, "RUB", date(2027, 1, 15), None)]
    assert one("в магазин сходила купила одежду 3 тыс. Продукты 2500") == [
        ("fact", "Одежда", "Одежда", 3000, "RUB", TODAY, None),
        ("fact", "Продукты", "Еда", 2500, "RUB", TODAY, None)]
    assert one("купила одежду 12 500")[0][3] == 12500


def test_даты_валюты_повторы():
    assert one("€200 краски") == [("fact", "Краски", "Творчество", 200, "EUR", TODAY, None)]
    assert one("кофе 350 вчера")[0][5] == TODAY - timedelta(days=1)
    assert one("турнир 27 декабря взнос 2500")[0][:2] == ("plan", "Турнир")
    assert one("заплатить за интернет каждый месяц 25 числа 900")[0][5:] == (
        date(2026, 12, 25), "month")
    # дата без денег — напоминание, названное своими словами
    assert one("15 января забрать работы с выставки") == [
        ("step", "Забрать работы выставки", "Творчество", None, "RUB", date(2027, 1, 15), None)]
    assert one("просто текст без суммы") == []
    # «еду» не должно находиться внутри «следующем»
    assert M.topic("в следующем месяце") == (None, M.OTHER)


def test_длинный_план_разбирает_ии():
    plan = ("Выставка «Зимний свет», галерея на Петровке 12. Взнос 3000 до 10.01. "
            "Подача работ 15.01 с 11 до 18. Вернисаж 20.01 в 19:00. Забрать работы 28.02.")
    assert M.looks_like_event(plan)
    assert not M.looks_like_event("купила продукты 3500")
    raw = ('Вот: {"title": "Зимний свет", "place": "Галерея", "address": "Петровка 12", '
           '"requirements": "до 3 работ, 50×70", "steps": ['
           '{"what": "Вернисаж", "date": "20.01.2027", "time": "19:00"}, '
           '{"what": "Взнос", "date": "10.01.2027", "amount": 3000, "currency": "RUB"}, '
           '{"what": "без даты", "date": ""}]}')
    data = M._event_from_json(raw, TODAY)
    assert [(s["title"], s["on_date"], s["amount"]) for s in data["steps"]] == [
        ("Взнос", date(2027, 1, 10), 3000.0), ("Вернисаж, 19:00", date(2027, 1, 20), None)]
    text = M.event_text(data, data["steps"], TODAY)
    assert "🏠 Петровка 12" in text and "Требования:" in text and "Стоит всего: <b>3 000 ₽</b>" in text


# ───────── база в памяти ─────────

@pytest.fixture
def store(monkeypatch):
    class Rows(dict):
        pass
    rows, events = Rows(), {}
    seq = {"n": 0}

    async def add_item(owner, item):
        seq["n"] += 1
        rows[seq["n"]] = {"id": seq["n"], "owner_id": owner, "kind": item["kind"],
                          "title": item["title"], "category": item.get("category") or M.OTHER,
                          "amount": item.get("amount"), "currency": item.get("currency") or "RUB",
                          "on_date": item["on_date"], "repeat": item.get("repeat"),
                          "status": "paid" if item["kind"] == "fact" else "open",
                          "event_id": item.get("event_id"), "note": item.get("note"),
                          "asked_on": None, "notified_on": None}
        return seq["n"]

    async def update_item(item_id, owner, **f):
        rows[item_id].update(f)

    async def get_item(item_id, owner):
        return dict(rows[item_id]) if item_id in rows else None

    async def delete_items(ids, owner):
        for i in ids:
            rows.pop(i, None)

    async def items_between(owner, d1, d2, kinds=("fact",), status=None):
        return sorted((dict(r) for r in rows.values()
                       if d1 <= r["on_date"] <= d2 and r["kind"] in kinds
                       and (status is None or r["status"] == status)),
                      key=lambda r: (r["on_date"], r["id"]))

    async def add_event(owner, ev):
        events[len(events) + 1] = {"id": len(events) + 1, **ev}
        return len(events)

    async def get_event(event_id, owner):
        steps = [r for r in rows.values() if r["event_id"] == event_id]
        return events.get(event_id), steps

    async def events_upcoming(owner, today):
        out = []
        for e in events.values():
            ahead = [r["on_date"] for r in rows.values()
                     if r["event_id"] == e["id"] and r["on_date"] >= today]
            if ahead:
                out.append({"id": e["id"], "title": e["title"], "next_on": min(ahead)})
        return out

    for name, fn in dict(add_item=add_item, update_item=update_item, get_item=get_item,
                         delete_items=delete_items, items_between=items_between,
                         add_event=add_event, get_event=get_event,
                         events_upcoming=events_upcoming).items():
        monkeypatch.setattr(M, name, fn)

    async def today():
        return TODAY
    monkeypatch.setattr(M, "_today", today)
    clock = {"now": datetime(2026, 12, 21, 13, 0)}

    async def now():
        return clock["now"]
    monkeypatch.setattr(M, "_now", now)
    import digest
    monkeypatch.setattr(digest, "night_hold", AsyncMock(return_value=False))
    monkeypatch.setattr(config, "ADMIN_ID", 1)
    rows.clock = clock
    return rows


class Chat:
    def __init__(self):
        self.sent = []

    async def answer(self, text, reply_markup=None, **kw):
        self.sent.append((text, reply_markup))
        return SimpleNamespace(delete=AsyncMock())

    async def edit_text(self, text, reply_markup=None, **kw):
        self.sent.append((text, reply_markup))


def test_главный_экран_считает_предстоящее_и_потраченное(store):
    for t in ["купила продукты 3500", "купила одежду 6000", "кофе 350",
              "30 числа заплатить за квартиру 40 тысяч", "25 числа кредит заплатить 12000",
              "10 числа заплатить за квартиру 40 тысяч"]:
        for i in M.parse_entry(t, TODAY):
            run(M.add_item(1, i))
    text = run(M.home_text(1, TODAY))
    assert "Предстоит до конца месяца: 52 000 ₽" in text
    assert "В январе уже заложено: <b>40 000 ₽</b>" in text
    assert "Потрачено в декабре: 9 850 ₽" in text
    assert "Одежда 6 000 ₽ · Еда 3 850 ₽" in text


def test_фраза_сохраняется_сразу_и_отменяется(store):
    chat = Chat()
    msg = SimpleNamespace(text="оплатила массаж 4000, повтор в след пятницу",
                          from_user=SimpleNamespace(id=1), answer=chat.answer)
    run(M.take_phrase(msg, SimpleNamespace(update_data=AsyncMock())))
    text, kb = chat.sent[-1]
    assert "💸 Потрачено: сегодня · Массаж — <b>4 000 ₽</b>" in text
    assert "🗓 Запланировано: 25 декабря, пт · Массаж — <b>4 000 ₽</b>" in text
    assert len(store) == 2
    undo = kb.inline_keyboard[0][0].callback_data
    run(M.undo(SimpleNamespace(data=undo, from_user=SimpleNamespace(id=1), answer=AsyncMock(),
                               message=chat)))
    assert store == {}


def test_после_даты_спрашивает_оплатили_и_закладываем(store):
    item_id = run(M.add_item(1, M.parse_entry("10 числа заплатить за квартиру 40 тысяч",
                                              date(2026, 12, 1))[0]))
    assert store[item_id]["on_date"] == date(2026, 12, 10)
    bot = SimpleNamespace(send_message=AsyncMock())
    run(M.check(bot))
    text = bot.send_message.call_args.args[1]
    assert "Квартира" in text and "Оплатили?" in text
    run(M.check(bot))
    assert bot.send_message.call_count == 1          # второй раз не спрашивает

    chat = Chat()
    run(M.pay(SimpleNamespace(data=f"mn_pay_{item_id}", from_user=SimpleNamespace(id=1),
                              answer=AsyncMock(), message=chat)))
    facts = [r for r in store.values() if r["kind"] == "fact"]
    assert [(f["title"], f["amount"]) for f in facts] == [("Квартира", 40000.0)]
    text, kb = chat.sent[-1]
    assert "В следующем месяце закладываем «Квартира» — 10 января" in text
    run(M.next_month(SimpleNamespace(data=f"mn_nx_{item_id}_m", from_user=SimpleNamespace(id=1),
                                     answer=AsyncMock(), message=chat)))
    nxt = [r for r in store.values() if r["kind"] == "plan" and r["status"] == "open"]
    assert [(r["on_date"], r["repeat"]) for r in nxt] == [(date(2027, 1, 10), "month")]

    # серия «каждый месяц» после оплаты закладывает следующий раз сама
    run(M.pay(SimpleNamespace(data=f"mn_pay_{nxt[0]['id']}", from_user=SimpleNamespace(id=1),
                              answer=AsyncMock(), message=chat)))
    assert "Следующий раз уже заложен: 10 февраля" in chat.sent[-1][0]


def test_накануне_напоминает_с_адресом_мероприятия(store):
    data = {"title": "Зимний свет", "address": "Петровка 12", "steps": [
        {"title": "Подача работ", "on_date": TODAY + timedelta(days=1), "amount": None,
         "currency": "RUB", "note": None}]}
    run(M.save_event(1, data))
    bot = SimpleNamespace(send_message=AsyncMock())
    run(M.check(bot))
    text = bot.send_message.call_args.args[1]
    assert "⏰ <b>Завтра</b>: Подача работ" in text
    assert "🎨 Зимний свет" in text and "🏠 Петровка 12" in text


def test_утро_в_семь_месяц_неделя_и_сегодня(store, settings):
    """1 февраля 2027 — понедельник: месяц, неделя и день одним сообщением"""
    feb1 = date(2027, 2, 1)
    for t, d in [("10 числа заплатить за квартиру 40 тысяч", feb1),
                 ("заплатить за интернет 900 сегодня", feb1),
                 ("массаж в пятницу заплатить 4000", feb1),
                 ("купила продукты 3500", date(2027, 1, 20))]:
        for i in M.parse_entry(t, d):
            run(M.add_item(1, i))
    bot = SimpleNamespace(send_message=AsyncMock())
    store.clock["now"] = datetime(2027, 2, 1, 6, 50)
    run(M.check(bot))
    assert bot.send_message.call_count == 0               # до семи молчит
    store.clock["now"] = datetime(2027, 2, 1, 7, 5)
    run(M.check(bot))
    text = bot.send_message.call_args_list[0].args[1]
    assert "📅 Февраль — плановый бюджет: 44 900 ₽" in text
    assert "В январе потрачено: 3 500 ₽" in text
    assert "🗓 Неделя 1–7 февраля: 4 900 ₽" in text
    assert "☀️ Сегодня: 900 ₽" in text
    run(M.check(bot))
    assert bot.send_message.call_count == 1               # раз в день

    # вторник: на сегодня ничего — сводки нет; приходит только вопрос
    # про вчерашний интернет «Оплатили?»
    store.clock["now"] = datetime(2027, 2, 2, 7, 0)
    run(M.check(bot))
    assert bot.send_message.call_count == 2
    assert "Связь" in bot.send_message.call_args.args[1]
    assert "Оплатили?" in bot.send_message.call_args.args[1]
    store.clock["now"] = datetime(2027, 2, 5, 7, 0)
    run(M.check(bot))
    friday = bot.send_message.call_args.args[1]
    assert friday.startswith("<b>☀️ Сегодня: 4 000 ₽</b>") and "Неделя" not in friday
