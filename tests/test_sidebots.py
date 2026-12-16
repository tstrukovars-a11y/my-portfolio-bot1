# Ёлка желаний и парковка: то, где ошибка стоит денег или чужого адреса.
import asyncio
import json
from datetime import datetime

import pytest

import parking
import sidebots
import wishlist


# --- парковка: деньги --------------------------------------------------

def test_час_бесплатно_дальше_по_тысяче():
    assert parking.price_for(1, 1, 1000) == 0
    assert parking.price_for(3, 1, 1000) == 2000
    assert parking.price_for(2, 0, 300) == 600


def test_комиссия_вверх_до_рубля_и_без_неё_на_бесплатном():
    assert parking.fee_for(1000, 10) == 100
    assert parking.fee_for(333, 10) == 34
    assert parking.fee_for(0, 10) == 0


@pytest.mark.parametrize("text, expected", [
    ("1 час бесплатно, дальше 1000", (1, 1000, 0)),
    ("первый час бесплатно, далее 1 000", (1, 1000, 0)),
    ("2 часа бесплатно потом 500", (2, 500, 0)),
    ("300", (0, 300, 0)),
    ("бесплатно", (0, 0, 0)),
    ("300 в час", (0, 300, 0)),
    ("2000 в сутки", (0, 0, 2000)),
    ("2 000 руб/сутки", (0, 0, 2000)),
    ("300 в час, 2000 в сутки", (0, 300, 2000)),
    ("сто рублей", None),
])
def test_цена_понимается_словами(text, expected):
    assert parking.parse_tariff(text) == expected


# --- парковка: график --------------------------------------------------

from datetime import date as _date

TODAY = _date(2026, 12, 16)


@pytest.mark.parametrize("text, expected", [
    ("пн-пт 9-19", {"d": "12345", "f": 9, "t": 19}),
    ("будни 08:00–20:00", {"d": "12345", "f": 8, "t": 20}),
    ("выходные круглосуточно", {"d": "67", "f": 0, "t": 24}),
    ("каждый день 22-7", {"d": "1234567", "f": 22, "t": 7}),
    ("пт-пн 10-22", {"d": "5671", "f": 10, "t": 22}),
    ("с 29 декабря по 7 января",
     {"d": "1234567", "f": 0, "t": 24, "a": "2026-12-29", "b": "2027-01-07"}),
    ("29.12-7.01",
     {"d": "1234567", "f": 0, "t": 24, "a": "2026-12-29", "b": "2027-01-07"}),
    ("1 января с 12 до 17",
     {"d": "1234567", "f": 12, "t": 17, "a": "2027-01-01", "b": "2027-01-01"}),
    ("декабрь будни с 9 до 18",
     {"d": "12345", "f": 9, "t": 18, "a": "2026-12-01", "b": "2026-12-31"}),
    ("декабрь выходные",
     {"d": "67", "f": 0, "t": 24, "a": "2026-12-01", "b": "2026-12-31"}),
])
def test_график_понимается_словами(text, expected):
    assert parking.parse_schedule(text, TODAY) == [expected]


def test_несколько_периодов_через_точку_с_запятой():
    rules = parking.parse_schedule("декабрь будни 9-18; с 29 декабря по 7 января", TODAY)
    assert parking.rules_label(rules) == \
        "декабрь, будни, 09:00–18:00; 29.12–07.01, круглосуточно"


def test_прошедшая_дата_значит_следующий_год():
    assert parking.parse_schedule("1 декабря с 10 до 12", TODAY)[0]["a"] == "2027-12-01"


def test_непонятный_график_не_превращается_в_круглосуточный():
    assert parking.parse_schedule("когда как", TODAY) is None


MON_23 = datetime(2026, 12, 14, 23, 0)      # понедельник
TUE_07 = datetime(2026, 12, 15, 7, 0)
TUE_12 = datetime(2026, 12, 15, 12, 0)
SAT_10 = datetime(2026, 12, 19, 10, 0)


from datetime import timedelta as _h


def test_ночной_график_переходит_через_полночь():
    night = [{"d": "1234567", "f": 20, "t": 8}]
    assert parking.covered(night, MON_23, MON_23 + _h(hours=9))
    assert not parking.covered(night, MON_23, MON_23 + _h(hours=10))
    assert parking.covered(night, TUE_07, TUE_07 + _h(hours=1))
    assert not parking.covered(night, TUE_12, TUE_12 + _h(hours=1))


def test_в_выходные_будничное_место_закрыто():
    week = [{"d": "12345", "f": 9, "t": 19}]
    assert not parking.covered(week, SAT_10, SAT_10 + _h(hours=1))
    assert parking.covered(week, TUE_12, TUE_12 + _h(hours=7))


def test_даты_ограничивают_график():
    rules = parking.parse_schedule("1 января с 12 до 17", TODAY)
    jan1 = datetime(2027, 1, 1, 12)
    assert parking.covered(rules, jan1, jan1 + _h(hours=5))
    assert not parking.covered(rules, jan1, jan1 + _h(hours=6))
    assert not parking.covered(rules, jan1 + _h(days=1), jan1 + _h(days=1, hours=1))


def test_новогодняя_ночь_через_полночь_и_через_год():
    rules = parking.parse_schedule("31 декабря с 20 до 2", TODAY)
    eve = datetime(2026, 12, 31, 20)
    assert parking.covered(rules, eve, eve + _h(hours=6))


def test_сутки_дешевле_часов_и_начатые_сутки():
    assert [parking.price_for(h, 0, 300, 2000) for h in (1, 6, 7, 24, 25, 48)] == \
        [300, 1800, 2000, 2000, 2300, 4000]
    assert [parking.price_for(h, 0, 0, 2000) for h in (1, 24, 25, 168)] == \
        [2000, 2000, 4000, 14000]
    assert parking.price_for(1, 1, 0, 2000) == 0


# --- парковка: окно, брони, баланс ----------------------------------

from datetime import timedelta as _td

DAY = {"days": "12345", "hour_from": 9, "hour_to": 19, "free_hours": 1, "price": 1000}
ROUND = {"days": "1234567", "hour_from": 0, "hour_to": 24, "free_hours": 1, "price": 1000}


def test_окно_должно_целиком_влезать_в_график():
    assert parking.offer(DAY, TUE_12, 6, [], 10_000, 10) == (5000, 500)
    assert parking.offer(DAY, TUE_12, 8, [], 10_000, 10) is None, "до 20:00, а открыто до 19"
    assert parking.offer(DAY, SAT_10, 1, [], 10_000, 10) is None, "в субботу будничное закрыто"


def test_чужая_бронь_закрывает_только_своё_время():
    booked = [(TUE_12 + _td(hours=2), TUE_12 + _td(hours=4))]       # 14:00–16:00
    assert parking.offer(ROUND, TUE_12, 2, booked, 10_000, 10)        # 12–14 — впритык, можно
    assert parking.offer(ROUND, TUE_12, 3, booked, 10_000, 10) is None
    assert parking.offer(ROUND, TUE_12 + _td(hours=4), 2, booked, 10_000, 10)


def test_без_баланса_у_владельца_виден_только_бесплатный_час():
    """Комиссию за платный вариант владелец не покроет и подтвердить
    не сможет — арендатор не должен такой вариант видеть."""
    assert parking.offer(ROUND, TUE_12, 1, [], 0, 10) == (0, 0)
    assert parking.offer(ROUND, TUE_12, 2, [], 0, 10) is None
    assert parking.offer(ROUND, TUE_12, 2, [], 100, 10) == (1000, 100)


def test_бронь_наперёд_на_другой_день():
    thursday_10 = TUE_12 + _td(days=2) - _td(hours=2)
    assert parking.offer(DAY, thursday_10, 3, [], 10_000, 10) == (2000, 200)


@pytest.mark.parametrize("cap, amount, hours, ok", [
    (0, 3000, 3, True), (1, 0, 3, True), (1, 300, 3, False),
    (300, 900, 3, True), (300, 901, 3, False), (500, 2000, 24, True)])
def test_фильтр_по_цене_за_час(cap, amount, hours, ok):
    assert parking.under_cap(amount, hours, cap) is ok


def test_окно_подписано_по_человечески():
    assert parking.window_label(TUE_12, 3) == "вт 15.12, 12:00–15:00"
    assert parking.window_label(MON_23, 9) == "пн 14.12, 23:00–вт 15.12 08:00"


def test_кнопки_поиска_влезают_в_телеграм():
    longest = f"p_rq_{10**6}_20261216_{parking.NOW}_24"
    assert len(longest.encode()) <= 64


# --- «заберите машину»: только владелец, только после срока, не спамом ---

from datetime import datetime as _dt

END = _dt(2026, 12, 15, 18, 0)
DONE_RENT = {"owner_id": 2, "renter_id": 1, "status": "done", "ends_at": END,
             "left_at": None, "kicked_at": None}


def test_до_конца_аренды_просить_нельзя():
    active = dict(DONE_RENT, status="active")
    ok, why = parking.may_kick(active, 2, END - _td(minutes=5))
    assert not ok and "не кончилось" in why


def test_после_срока_владелец_может_попросить():
    assert parking.may_kick(DONE_RENT, 2, END + _td(minutes=1)) == (True, "")


def test_просит_только_владелец():
    assert parking.may_kick(DONE_RENT, 1, END + _td(minutes=1))[0] is False


def test_не_чаще_раза_в_десять_минут():
    kicked = dict(DONE_RENT, kicked_at=END + _td(minutes=1))
    assert not parking.may_kick(kicked, 2, END + _td(minutes=5))[0]
    assert parking.may_kick(kicked, 2, END + _td(minutes=12))[0]


def test_уехал_значит_просить_не_о_чем():
    gone = dict(DONE_RENT, left_at=END)
    ok, why = parking.may_kick(gone, 2, END + _td(minutes=30))
    assert not ok and "уехал" in why


def test_в_домовой_чат_бот_ничего_не_пишет_сам():
    """Объявления о новых местах убраны: всё — между двумя людьми."""
    import inspect
    src = inspect.getsource(parking)
    assert "def announce" not in src
    kick_src = inspect.getsource(parking.kick)
    assert 'r["renter_id"]' in kick_src and "house" not in kick_src


def test_в_домовом_чате_бот_не_откликается_на_чужие_команды():
    import inspect
    src = inspect.getsource(parking)
    assert 'F.text.startswith("/")' not in src


# --- ёлка: что уходит в браузер ---------------------------------------

ITEM = {"id": 7, "title": "Наушники", "price": 9990, "mode": "gift",
        "status": "free", "collected": 0, "giver_id": None,
        "url": "https://ozon.ru/product/123"}


def test_ссылку_на_подарок_целиком_видит_только_взявший_бронь():
    """Увидев ссылку раньше брони, человек купит без неё — и подарок
    придёт дважды."""
    assert "url" not in wishlist.public_item(ITEM, viewer=5, owner=False)
    held = dict(ITEM, status="held", giver_id=5)
    assert wishlist.public_item(held, viewer=5, owner=False)["url"]
    assert "url" not in wishlist.public_item(held, viewer=6, owner=False)


def test_на_сбор_ссылку_видят_все():
    chip = dict(ITEM, mode="chip")
    assert wishlist.public_item(chip, viewer=6, owner=False)["url"]


def test_адрес_не_уходит_тому_кто_не_дарит(monkeypatch):
    tree = {"id": 1, "owner_id": 1, "owner_name": "Таня", "recipient": "Татьяна",
            "phone": "+79990000000", "address": "ПВЗ Озон, Лесная 5",
            "collect_url": ""}

    async def by_slug(slug):
        return tree

    async def its(tree_id):
        return [dict(ITEM), dict(ITEM, id=8, status="held", giver_id=5)]

    monkeypatch.setattr(wishlist, "tree_by_slug", by_slug)
    monkeypatch.setattr(wishlist, "items", its)
    stranger = asyncio.run(wishlist.view("x", viewer=6))
    giver = asyncio.run(wishlist.view("x", viewer=5))
    assert "deliver" not in stranger
    assert "Лесная" not in json.dumps(stranger, ensure_ascii=False)
    assert giver["deliver"]["address"] == "ПВЗ Озон, Лесная 5"


def test_запрос_страницы_без_подписи_телеграма_отклоняется(monkeypatch):
    monkeypatch.setenv("WISH_BOT_TOKEN", "123:abc")
    code, body = asyncio.run(wishlist.handle_api(
        json.dumps({"initData": "user=%7B%22id%22%3A5%7D&hash=bad",
                    "t": "x", "action": "reserve", "item": 7}).encode()))
    assert code == 403


def test_цена_из_текста():
    assert wishlist.parse_price("4 990 ₽") == 4990
    assert wishlist.parse_price("1500,50") == 1500
    assert wishlist.parse_price("много") == 0


# --- общее: свой адрес и свой секрет у каждого бота -------------------

def test_чужой_бот_и_чужой_секрет_не_проходят():
    assert asyncio.run(sidebots.handle_webhook("/webhook/nope", {}, b"{}")) == 404
    sidebots.RUNNING["wish"] = {"secret": "s1", "bot": None, "dp": None}
    try:
        code = asyncio.run(sidebots.handle_webhook(
            "/webhook/wish", {"x-telegram-bot-api-secret-token": "s2"}, b"{}"))
        assert code == 403
    finally:
        sidebots.RUNNING.pop("wish", None)


def test_секрет_не_меняется_от_перезапуска():
    assert sidebots.secret_of("123:abc") == sidebots.secret_of("123:abc")
    assert sidebots.secret_of("123:abc") != sidebots.secret_of("456:def")


def test_без_токена_бот_не_стартует_и_акцент_не_падает(monkeypatch):
    monkeypatch.delenv("WISH_BOT_TOKEN", raising=False)
    monkeypatch.delenv("PARK_BOT_TOKEN", raising=False)
    assert asyncio.run(sidebots.start("")) == []


# --- парковка: только соседи из подключённого домового чата -----------

import types as _types

HOUSE, OTHER_HOUSE = -100111, -100222


class FakeBot:
    def __init__(self, members):
        self.members = members          # {(чат, человек): статус}
        self.asked = 0

    async def get_chat_member(self, chat_id, user_id):
        self.asked += 1
        status = self.members.get((chat_id, user_id))
        if status is None:
            raise RuntimeError("user not found")
        return _types.SimpleNamespace(status=status, is_member=status == "restricted")


@pytest.fixture
def house(monkeypatch):
    parking._members.clear()
    bot = FakeBot({(HOUSE, 1): "member", (HOUSE, 2): "administrator",
                   (HOUSE, 3): "left", (OTHER_HOUSE, 4): "member"})
    monkeypatch.setitem(parking.BOT, "bot", bot)

    async def houses():
        return {HOUSE: "ЖК Лесной", OTHER_HOUSE: "ЖК Речной"}

    monkeypatch.setattr(parking, "houses", houses)
    monkeypatch.setattr(parking.config, "is_admin", lambda uid: False)
    yield bot
    parking._members.clear()


def test_сосед_это_тот_кого_телеграм_видит_в_чате(house):
    assert asyncio.run(parking.is_member(HOUSE, 1))
    assert asyncio.run(parking.is_member(HOUSE, 2))
    assert not asyncio.run(parking.is_member(HOUSE, 3)), "вышел из чата — не сосед"
    assert not asyncio.run(parking.is_member(HOUSE, 99)), "не нашёлся — не сосед"


def test_ответ_телеграма_помним_а_не_спрашиваем_каждый_раз(house):
    asyncio.run(parking.is_member(HOUSE, 1))
    asyncio.run(parking.is_member(HOUSE, 1))
    assert house.asked == 1


def test_чужой_не_проходит_дальше_первого_экрана(house):
    said = []

    class Target:
        async def answer(self, text, **kw):
            said.append(text)

    assert asyncio.run(parking.neighbour(Target(), 99)) is None
    assert "только для соседей" in said[0]
    assert asyncio.run(parking.neighbour(Target(), 1)) == {HOUSE: "ЖК Лесной"}


def test_пока_ни_один_чат_не_подключён_парковка_закрыта(monkeypatch):
    async def none():
        return {}
    monkeypatch.setattr(parking, "houses", none)
    said = []

    class Target:
        async def answer(self, text, **kw):
            said.append(text)

    assert asyncio.run(parking.neighbour(Target(), 1)) is None
    assert "подключите свой дом" in said[0].lower()


def _spots(monkeypatch, spots, taken=None):
    async def all_(sql, *a):
        return [dict(s) for s in spots]

    async def taken_of(ids):
        return taken or {}

    async def rich(owner):
        return 10_000

    async def pct():
        return 10

    monkeypatch.setattr(parking, "_all", all_)
    monkeypatch.setattr(parking, "taken_of", taken_of)
    monkeypatch.setattr(parking, "balance", rich)
    monkeypatch.setattr(parking, "percent", pct)


SPOT = {"id": 1, "owner_id": 2, "house_id": HOUSE, "days": "1234567",
        "hour_from": 0, "hour_to": 24, "free_hours": 1, "price": 1000,
        "active": True, "place": "12", "floor": "-1", "landmark": ""}


def _found(viewer, houses_, hours=3, cap=0):
    return [(sp["id"], amount) for sp, amount, _ in
            asyncio.run(parking.search(viewer, houses_, TUE_12, hours, cap))]


def test_сосед_видит_места_только_своего_дома(house, monkeypatch):
    _spots(monkeypatch, [SPOT, dict(SPOT, id=2, owner_id=4, house_id=OTHER_HOUSE)])
    assert [i for i, _ in _found(1, {HOUSE})] == [1]


def test_владелец_ушёл_из_чата_и_его_место_пропало(house, monkeypatch):
    _spots(monkeypatch, [dict(SPOT, owner_id=3)])
    assert _found(1, {HOUSE}) == []


def test_место_без_дома_не_видно_никому(house, monkeypatch):
    _spots(monkeypatch, [dict(SPOT, house_id=None)])
    assert _found(1, {HOUSE}) == []


def test_сначала_дешёвые_и_фильтр_по_цене(house, monkeypatch):
    _spots(monkeypatch, [SPOT, dict(SPOT, id=2, price=300), dict(SPOT, id=3, price=0)])
    assert _found(1, {HOUSE}) == [(3, 0), (2, 600), (1, 2000)]
    assert [i for i, _ in _found(1, {HOUSE}, cap=500)] == [3, 2]
    assert [i for i, _ in _found(1, {HOUSE}, cap=1)] == [3]


def test_занятое_на_это_время_не_показывается(house, monkeypatch):
    _spots(monkeypatch, [SPOT, dict(SPOT, id=2)],
           taken={1: [(TUE_12 + _td(hours=1), TUE_12 + _td(hours=2))]})
    assert [i for i, _ in _found(1, {HOUSE})] == [2]


def test_своё_место_себе_не_предлагается(house, monkeypatch):
    _spots(monkeypatch, [SPOT])
    assert _found(2, {HOUSE}) == []


def test_старая_кнопка_не_пускает_к_чужому_месту(house):
    """Кнопка из старого сообщения живёт долго — проверка на каждом шаге."""
    assert asyncio.run(parking.house_of_spot(SPOT, 1)) == "ЖК Лесной"
    assert asyncio.run(parking.house_of_spot(SPOT, 4)) == ""
    assert asyncio.run(parking.house_of_spot(dict(SPOT, owner_id=3), 1)) == ""


def test_в_заявке_видно_что_человек_из_домового_чата():
    line = parking.contact_line({"name": "Анна", "phone": "+7999"}, "ЖК Лесной")
    assert "состоит в чате «ЖК Лесной»" in line


def test_чат_подключает_владелица_сервиса_а_не_кто_попало():
    """Иначе мошенник завёл бы свой «домовой» чат и позвал туда соседей."""
    import inspect
    src = inspect.getsource(parking.bind_house)
    assert "config.is_admin(user.id)" in src and "p_hok_" in src
    decide = inspect.getsource(parking.decide_house)
    assert "config.is_admin(call.from_user.id)" in decide


# --- тестовый дом: проверить без настоящего домового чата ----------------

@pytest.fixture
def test_house(monkeypatch):
    store = {}

    async def get(key):
        return store.get(key)

    async def put(key, value):
        store[key] = value

    monkeypatch.setattr(parking.database, "get_setting", get)
    monkeypatch.setattr(parking.database, "set_setting", put)
    monkeypatch.setattr(parking.config, "is_admin", lambda uid: uid == 1)
    return store


def test_в_тестовом_доме_соседи_по_списку_а_не_по_телеграму(test_house):
    asyncio.run(parking.add_test_member(1))
    assert asyncio.run(parking.is_member(parking.TEST_HOUSE, 1))
    assert not asyncio.run(parking.is_member(parking.TEST_HOUSE, 5))


def test_номер_тестового_дома_не_совпадёт_с_настоящим_чатом():
    assert parking.TEST_HOUSE > 0, "у групп и каналов Телеграма номера отрицательные"


def test_в_тестовом_доме_своё_место_можно_снять(house, monkeypatch):
    spot = dict(SPOT, house_id=parking.TEST_HOUSE, owner_id=1)

    async def members():
        return {1}

    monkeypatch.setattr(parking, "test_members", members)
    _spots(monkeypatch, [spot, dict(SPOT, id=2, owner_id=1)])
    assert [i for i, _ in _found(1, {HOUSE, parking.TEST_HOUSE})] == [1], \
        "в настоящем доме своё место себе по-прежнему не предлагается"


def test_тест_включается_только_владелице():
    import inspect
    src = inspect.getsource(parking.admin)
    assert src.index("config.is_admin") < src.index("test_mode")


def test_кто_не_сосед_видит_как_подключить_свой_дом(house):
    said = []

    class Target:
        async def answer(self, text, reply_markup=None, **k):
            said.append((text, reply_markup))

    assert asyncio.run(parking.neighbour(Target(), 99)) is None
    text, kb = said[0]
    assert "подключите свой дом" in text.lower()
    assert kb.inline_keyboard[0][0].callback_data == "p_connect"


def test_бота_добавили_кнопкой_и_это_просьба_подключить():
    """«Добавить бота в чат» ведёт по ссылке ?startgroup=house — Телеграм
    присылает в чат «/start house», и это то же самое, что /house."""
    import inspect
    assert '"house"' in inspect.getsource(parking.in_group)
    assert "startgroup=house" in inspect.getsource(parking.connect)


def test_период_с_первого_по_последний_день_включительно():
    first, last = _date(2026, 12, 31), _date(2027, 1, 2)
    code, h, hours = parking.period_window(first, last, datetime(2026, 12, 16, 13, 5))
    assert (code, h, hours) == ("20261231", "00", 72)
    start = datetime(2026, 12, 31)
    assert parking.window_label(start, hours) == "чт 31.12, 00:00–сб 02.01 24:00"


def test_период_с_сегодня_начинается_с_этой_минуты():
    now = datetime(2026, 12, 16, 13, 5)
    assert parking.period_window(now.date(), _date(2026, 12, 17), now) == \
        ("20261216", parking.NOW, 35)


def test_кнопки_периода_влезают_в_телеграм():
    assert len("p_qp2_20261231_20270102".encode()) <= 64


def test_цена_после_слова():
    assert parking.parse_tariff("1 час бесплатно, дальше 1000 сутки 5000") == (1, 1000, 5000)
    assert parking.parse_tariff("за час 300, за сутки 2000") == (0, 300, 2000)


def test_своё_место_в_поиске_видно_с_объяснением(house, monkeypatch):
    """Владелец ищет и не видит своего места — думает, что оно не
    сохранилось. Теперь под выдачей сказано, видят ли его соседи."""
    own = dict(SPOT, owner_id=1, free_hours=1, price=1000)
    _spots(monkeypatch, [own])

    async def poor(owner):
        return 0

    monkeypatch.setattr(parking, "balance", poor)
    notes = asyncio.run(parking.own_notes(1, {HOUSE}, TUE_12, 3))
    assert len(notes) == 1 and "не видят" in notes[0] and "200 ₽" in notes[0]
    notes = asyncio.run(parking.own_notes(1, {HOUSE}, TUE_12, 1))
    assert "видят его за бесплатно" in notes[0]


def test_своё_место_закрытое_по_графику(house, monkeypatch):
    own = dict(SPOT, owner_id=1, rules='[{"d":"12345","f":9,"t":19}]')
    _spots(monkeypatch, [own])
    notes = asyncio.run(parking.own_notes(1, {HOUSE}, SAT_10, 1))
    assert "по вашему графику" in notes[0]


def test_править_график_и_цену_может_только_владелец():
    import inspect
    assert "_own_spot" in inspect.getsource(parking.edit_schedule)
    assert "_own_spot" in inspect.getsource(parking.edit_price)
    assert 'sp["owner_id"] != call.from_user.id' in inspect.getsource(parking._own_spot)


def test_с_мест_владелицы_сервиса_комиссии_нет(monkeypatch):
    monkeypatch.setattr(parking.config, "is_admin", lambda uid: uid == 1)

    async def ten():
        return 10

    monkeypatch.setattr(parking, "percent", ten)
    assert asyncio.run(parking.percent_for(1)) == 0
    assert asyncio.run(parking.percent_for(2)) == 10


def test_правило_без_дат_названо_всегда():
    assert parking.rule_label({"d": "1234567", "f": 0, "t": 24}) == \
        "всегда, каждый день, круглосуточно (без конечной даты)"


def test_реквизиты_задаёт_только_владелица():
    import inspect
    assert "config.is_admin" in inspect.getsource(parking.payset_ask)
    assert "config.is_admin" in inspect.getsource(parking.payset_save)
