# Шашки: правила проверяем целиком — ошибку в них видят оба игрока сразу.
import types

import checkers as ck

E = ck.EMPTY


def sq(name: str) -> int:
    """«c3» → номер клетки. Белые внизу: первая горизонталь — нижний ряд."""
    col = "abcdefgh".index(name[0])
    row = 8 - int(name[1])
    return row * 8 + col


def board(**pieces) -> str:
    cells = [E] * 64
    for name, ch in pieces.items():
        cells[sq(name)] = ch
    return "".join(cells)


def game(b, turn="w", **extra):
    g = ck.new_game(id=1, board=b, turn=turn)
    g.update(extra)
    return g


def user(uid, name="Игрок"):
    return types.SimpleNamespace(id=uid, first_name=name, last_name=None)


# --- начало ------------------------------------------------------------

def test_расстановка_по_двенадцать_на_тёмных_полях():
    b = ck.start_board()
    assert ck.count(b, "w") == 12 and ck.count(b, "b") == 12
    assert b[sq("a1")] == "w" and b[sq("h8")] == "b"
    assert all(ck.dark(i) for i in range(64) if b[i] != E)


def test_белые_ходят_первыми():
    g = ck.new_game(id=1)
    assert g["turn"] == "w"
    ok, why = ck.press(g, sq("b6"))
    assert not ok and "белые" in why


def test_простая_шашка_ходит_только_вперёд():
    b = board(c3="w")
    assert sorted(ck.targets(b, "w", sq("c3"))) == sorted([sq("b4"), sq("d4")])


# --- бить обязательно --------------------------------------------------

def test_если_можно_бить_тихий_ход_запрещён():
    b = board(c3="w", g3="w", d4="b")
    assert ck.targets(b, "w", sq("g3")) == {}
    g = game(b)
    ok, why = ck.press(g, sq("g3"))
    assert not ok and "обязательно" in why


def test_простая_бьёт_и_назад():
    b = board(c3="w", d2="b")
    assert ck.targets(b, "w", sq("c3")) == {sq("e1"): sq("d2")}


def test_бой_продолжается_той_же_шашкой_и_сбитые_снимаются_в_конце():
    g = game(board(a1="w", b2="b", d4="b", h8="b"))
    ck.press(g, sq("a1"))
    ck.press(g, sq("c3"))
    assert g["chain"] and g["sel"] == sq("c3") and g["turn"] == "w"
    assert g["board"][sq("b2")] == ck.TAKEN
    ok, why = ck.press(g, sq("h8"))
    assert not ok and "дальше" in why
    ck.press(g, sq("e5"))
    assert g["turn"] == "b" and not g["chain"]
    assert g["board"][sq("b2")] == E and g["board"][sq("d4")] == E


def test_турецкий_удар_через_сбитую_второй_раз_не_прыгают():
    """Сбитая в этом ходу шашка стоит до конца хода и загораживает путь."""
    b = board(e5="W", d4="b", f4="b", d6="b")
    after = ck.apply_jump(b, sq("e5"), sq("c3"), sq("d4"))
    landings = [l for l, cap in ck.jumps(after, sq("c3"))]
    assert sq("e5") not in landings and sq("f6") not in landings


# --- дамка -------------------------------------------------------------

def test_шашка_на_последнем_ряду_становится_дамкой():
    g = game(board(b6="w", h8="b", a1="b"))
    ck.press(g, sq("b6")) and ck.press(g, sq("a7"))
    g["turn"] = "w"
    ck.press(g, sq("a7"))
    ck.press(g, sq("b8"))
    assert g["board"][sq("b8")] == "W"


def test_дамка_ходит_на_любое_расстояние():
    b = board(a1="W")
    assert len(ck.targets(b, "w", sq("a1"))) == 7


def test_дамка_бьёт_издалека_и_встаёт_за_шашкой_куда_угодно():
    b = board(a1="W", d4="b")
    assert ck.targets(b, "w", sq("a1")) == {
        sq("e5"): sq("d4"), sq("f6"): sq("d4"), sq("g7"): sq("d4"), sq("h8"): sq("d4")}


def test_дамка_обязана_встать_туда_откуда_бьёт_дальше():
    b = board(a1="W", c3="b", e7="b")
    assert ck.targets(b, "w", sq("a1")) == {sq("f6"): sq("c3")}


def test_простая_ставшая_дамкой_в_бою_бьёт_дальше_как_дамка():
    """b6 бьёт c7 и встаёт на d8 дамкой. Чёрная на f6 не рядом — простая
    её не достала бы, а дамка достаёт издалека и обязана бить."""
    g = game(board(b6="w", c7="b", f6="b", a1="b"))
    ck.press(g, sq("b6"))
    ck.press(g, sq("d8"))
    assert g["board"][sq("d8")] == "W"
    assert g["chain"] and g["turn"] == "w"
    ck.press(g, sq("h4"))
    assert g["turn"] == "b"
    assert g["board"][sq("c7")] == E and g["board"][sq("f6")] == E


# --- конец партии ------------------------------------------------------

def test_все_сбиты_значит_проиграл():
    g = game(board(c3="w", d4="b"))
    ck.press(g, sq("c3"))
    ck.press(g, sq("e5"))
    assert g["finished"] and g["result"] == "w"


def test_запертый_проигрывает():
    g = game(board(a1="w", h8="b", g7="w", f6="w"), turn="w")
    assert ck.has_moves(g["board"], "b") is False


def test_сдаться_может_только_игрок():
    g = game(ck.start_board(), w_id=1, b_id=2)
    ok, why = ck.resign(g, user(3), private=False)
    assert not ok
    ok, _ = ck.resign(g, user(2), private=False)
    assert ok and g["result"] == "w"


# --- кто садится за доску ---------------------------------------------

def test_первый_нажавший_белую_садится_за_белых_второй_за_чёрных():
    g = ck.new_game(id=1)
    assert ck.take_turn(g, user(1, "Аня"), sq("c3"), private=False)[0]
    assert g["w_id"] == 1
    ck.take_turn(g, user(1, "Аня"), sq("d4"), private=False)
    assert g["turn"] == "b"
    ok, why = ck.take_turn(g, user(1, "Аня"), sq("d6"), private=False)
    assert not ok, "за обе стороны в группе не играют"
    assert ck.take_turn(g, user(2, "Борис"), sq("d6"), private=False)[0]
    assert g["b_id"] == 2
    ok, why = ck.take_turn(g, user(3), sq("e5"), private=False)
    assert not ok and "занята" in why


def test_в_личке_человек_ходит_за_обоих():
    g = ck.new_game(id=1)
    ck.take_turn(g, user(1), sq("c3"), private=True)
    ck.take_turn(g, user(1), sq("d4"), private=True)
    assert ck.take_turn(g, user(1), sq("d6"), private=True)[0]


def test_доска_влезает_в_кнопки_телеграма():
    markup = ck.keyboard(ck.new_game(id=123456))
    buttons = [b for row in markup.inline_keyboard for b in row]
    assert len(buttons) <= 100
    assert all(len(row) <= 8 for row in markup.inline_keyboard)
    assert all(b.text.strip() or b.text == ck.LIGHT for b in buttons)
    assert all(len(b.callback_data.encode()) <= 64 for b in buttons)


def test_доска_в_шахматном_порядке_и_ходы_зелёные():
    g = ck.new_game(id=1)
    ck.press(g, sq("c3"))
    rows = ck.keyboard(g).inline_keyboard[:8]
    cell = lambda name: rows[sq(name) // 8][sq(name) % 8]
    assert cell("a1").style == "primary" and cell("b1").style is None
    assert cell("b4").style == "success" and cell("d4").style == "success"
    assert cell("b4").text == ck.TARGET, "без цвета место хода всё равно видно"



# --- часы: по 10 минут на партию каждому ---------------------------

from datetime import datetime, timedelta

T0 = datetime(2026, 12, 14, 12, 0, 0)
TEN = ck.GAME_SECONDS


def later(sec):
    return T0 + timedelta(seconds=sec)


def seated():
    """Белые сели в 0 с и сходили на 4-й секунде, чёрные сели на 10-й."""
    g = ck.new_game(id=1)
    ck.take_turn(g, user(1, "Аня"), sq("c3"), private=False, now=T0)
    ck.take_turn(g, user(1, "Аня"), sq("d4"), private=False, now=later(4))
    ck.take_turn(g, user(2, "Борис"), sq("f6"), private=False, now=later(10))
    return g


def test_у_каждого_по_десять_минут():
    assert TEN == 600
    g = ck.new_game(id=1)
    assert ck.bank(g, "w") == ck.bank(g, "b") == 600


def test_часы_белых_пошли_когда_белые_сели():
    g = ck.new_game(id=1)
    ck.take_turn(g, user(1), sq("c3"), private=False, now=T0)
    assert g["deadline"] == later(600)


def test_сходил_и_время_ушло_только_у_него():
    g = seated()
    assert g["w_left"] == 596
    assert ck.bank(g, "b") == 600
    assert g["deadline"] == later(610)


def test_пока_второй_не_сел_часы_чёрных_стоят():
    g = ck.new_game(id=1)
    ck.take_turn(g, user(1), sq("c3"), private=False, now=T0)
    ck.take_turn(g, user(1), sq("d4"), private=False, now=later(5))
    assert g["turn"] == "b" and g["deadline"] is None


def test_время_копится_от_хода_к_ходу():
    g = seated()
    ck.take_turn(g, user(2), sq("e5"), private=False, now=later(70))   # чёрные думали 60 с
    assert g["b_left"] == 540
    ck.take_turn(g, user(1), sq("d4"), private=False, now=later(80))
    ck.take_turn(g, user(1), sq("f6"), private=False, now=later(100))  # белые бьют, думали 30 с
    assert g["w_left"] == 566
    assert g["deadline"] == later(100 + 540)


def test_выбор_шашки_часы_не_останавливает():
    g = seated()
    ck.take_turn(g, user(2), sq("f6"), private=False, now=later(30))
    assert g["deadline"] == later(610)


def test_кончилось_время_проиграл():
    g = seated()
    assert ck.flag(g, later(609)) is False
    assert ck.flag(g, later(610)) is True
    assert g["finished"] and g["result"] == "w" and g["timeout"]
    assert g["b_left"] == 0
    assert "вышло время" in ck.caption(g)


def test_нажатие_после_срока_не_ходит_а_заканчивает_партию():
    """Часы живут в памяти: после перезапуска их могло не быть, и первым
    о просрочке узнаёт нажатие."""
    g = seated()
    done, why = ck.take_turn(g, user(2), sq("f6"), private=False, now=later(700))
    assert done and "Время" in why and g["result"] == "w"


def test_в_личке_часов_нет():
    g = ck.new_game(id=1, chat_id=555)
    ck.take_turn(g, user(1), sq("c3"), private=True, now=T0)
    ck.take_turn(g, user(1), sq("d4"), private=True, now=T0)
    assert g["deadline"] is None
    assert "⏱" not in ck.caption(g)


def test_в_подписи_часы_обоих_и_стрелка_у_думающего():
    g = seated()
    text = ck.caption(g, now=later(40))
    assert "⚪ 9:56" in text and "⚫ 9:30 ◀" in text


def test_сдался_часы_встали():
    g = seated()
    ck.resign(g, user(2), private=False, now=later(20))
    assert g["deadline"] is None and g["b_left"] == 590


def test_часы_сами_ставят_флажок_и_перерисовывают(monkeypatch):
    import asyncio
    g = seated()
    g["deadline"] = ck.utcnow() - timedelta(seconds=1)
    g["chat_id"], g["msg_id"] = -10, 20
    stored, drawn = {}, []

    async def load(game_id=None, inline_id=None):
        return dict(g)

    async def save(x):
        stored.update(x)
        return True

    async def redraw(bot, x):
        drawn.append(x["finished"])

    monkeypatch.setattr(ck, "load", load)
    monkeypatch.setattr(ck, "save", save)
    monkeypatch.setattr(ck, "redraw", redraw)
    asyncio.run(ck.watch(None, 1, g["deadline"]))
    assert stored["timeout"] and stored["result"] == "w"
    assert drawn == [True], "пропущенные отметки не перерисовываются по три раза"


def test_устаревшие_часы_молчат(monkeypatch):
    """Ход сделан — у доски новый срок, старые часы уходят тихо."""
    import asyncio
    g = seated()
    old = ck.utcnow() - timedelta(seconds=1)
    g["deadline"] = ck.utcnow() + timedelta(seconds=300)

    async def load(game_id=None, inline_id=None):
        return dict(g)

    async def boom(*a, **k):
        raise AssertionError("не должны были трогать доску")

    monkeypatch.setattr(ck, "load", load)
    monkeypatch.setattr(ck, "save", boom)
    monkeypatch.setattr(ck, "redraw", boom)
    asyncio.run(ck.watch(None, 1, old))
