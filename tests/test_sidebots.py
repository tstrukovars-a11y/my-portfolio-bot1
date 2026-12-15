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
    ("1 час бесплатно, дальше 1000", (1, 1000)),
    ("первый час бесплатно, далее 1 000", (1, 1000)),
    ("2 часа бесплатно потом 500", (2, 500)),
    ("300", (0, 300)),
    ("бесплатно", (0, 0)),
])
def test_цена_понимается_словами(text, expected):
    assert parking.parse_tariff(text) == expected


# --- парковка: график --------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ("пн-пт 9-19", ("12345", 9, 19)),
    ("будни 08:00–20:00", ("12345", 8, 20)),
    ("выходные круглосуточно", ("67", 0, 24)),
    ("каждый день 22-7", ("1234567", 22, 7)),
    ("пт-пн 10-22", ("5671", 10, 22)),
])
def test_график_понимается_словами(text, expected):
    assert parking.parse_schedule(text) == expected


def test_непонятный_график_не_превращается_в_круглосуточный():
    assert parking.parse_schedule("когда как") is None


MON_23 = datetime(2026, 12, 14, 23, 0)      # понедельник
TUE_07 = datetime(2026, 12, 15, 7, 0)
TUE_12 = datetime(2026, 12, 15, 12, 0)
SAT_10 = datetime(2026, 12, 19, 10, 0)


def test_ночной_график_переходит_через_полночь():
    assert parking.minutes_left("1234567", 20, 8, MON_23) == 9 * 60
    assert parking.minutes_left("1234567", 20, 8, TUE_07) == 60
    assert parking.minutes_left("1234567", 20, 8, TUE_12) == 0


def test_в_выходные_будничное_место_закрыто():
    assert parking.minutes_left("12345", 9, 19, SAT_10) == 0
    assert parking.minutes_left("12345", 9, 19, TUE_12) == 7 * 60


def test_нельзя_взять_дольше_чем_открыто_место():
    spot = {"days": "12345", "hour_from": 9, "hour_to": 19,
            "free_hours": 1, "price": 1000}
    hours = [h for h, _, _ in parking.hour_options(spot, TUE_12, 10_000, 10)]
    assert hours == [1, 2, 3, 4, 6]


def test_без_баланса_у_владельца_виден_только_бесплатный_час():
    """Комиссию за платный вариант владелец не покроет и подтвердить
    не сможет — арендатор не должен такой вариант видеть."""
    spot = {"days": "1234567", "hour_from": 0, "hour_to": 24,
            "free_hours": 1, "price": 1000}
    assert parking.hour_options(spot, TUE_12, 0, 10) == [(1, 0, 0)]
    assert [h for h, _, _ in parking.hour_options(spot, TUE_12, 100, 10)] == [1, 2]


def test_бесплатное_место_без_комиссии_и_без_баланса():
    spot = {"days": "1234567", "hour_from": 0, "hour_to": 24,
            "free_hours": 0, "price": 0}
    assert len(parking.hour_options(spot, TUE_12, 0, 10)) == len(parking.HOUR_CHOICES)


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
    assert "/дом" in said[0]


def _spots(monkeypatch, spots):
    async def all_(sql, *a):
        return [dict(s) for s in spots]

    async def nothing():
        return set()

    async def rich(owner):
        return 10_000

    async def now():
        return TUE_12

    async def pct():
        return 10

    monkeypatch.setattr(parking, "_all", all_)
    monkeypatch.setattr(parking, "busy_spots", nothing)
    monkeypatch.setattr(parking, "balance", rich)
    monkeypatch.setattr(parking, "local_now", now)
    monkeypatch.setattr(parking, "percent", pct)


SPOT = {"id": 1, "owner_id": 2, "house_id": HOUSE, "days": "1234567",
        "hour_from": 0, "hour_to": 24, "free_hours": 1, "price": 1000,
        "active": True, "place": "12", "floor": "-1", "landmark": ""}


def test_сосед_видит_места_только_своего_дома(house, monkeypatch):
    _spots(monkeypatch, [SPOT, dict(SPOT, id=2, owner_id=4, house_id=OTHER_HOUSE)])
    seen = asyncio.run(parking.free_now(1, {HOUSE}))
    assert [sp["id"] for sp, _ in seen] == [1]


def test_владелец_ушёл_из_чата_и_его_место_пропало(house, monkeypatch):
    _spots(monkeypatch, [dict(SPOT, owner_id=3)])
    assert asyncio.run(parking.free_now(1, {HOUSE})) == []


def test_место_без_дома_не_видно_никому(house, monkeypatch):
    _spots(monkeypatch, [dict(SPOT, house_id=None)])
    assert asyncio.run(parking.free_now(1, {HOUSE})) == []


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
