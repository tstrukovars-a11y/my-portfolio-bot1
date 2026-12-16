"""ИИ-соперник в шашках: ходит по правилам, не зевает, не даёт ходить за себя."""
import asyncio
import random
import types

import checkers as ck
import checkers_ai as ai


def board_with(pieces: dict) -> str:
    cells = [ck.EMPTY] * 64
    for cell, ch in pieces.items():
        cells[cell] = ch
    return "".join(cells)


def cell(name: str) -> int:
    """«c3» → номер клетки (белые внизу, ряд 1 — нижний)."""
    col = "abcdefgh".index(name[0])
    row = 8 - int(name[1])
    return row * 8 + col


def test_ходы_бота_законны_в_каждой_партии():
    """Пятьдесят полуходов ИИ против ИИ: каждый шаг каждого хода
    проходит ту же проверку, что нажатие человека."""
    rng = random.Random(1)
    for seed in range(3):
        g = ck.new_game(id=1)
        for _ in range(50):
            if g["finished"]:
                break
            for i, to, cap in ai.choose(g["board"], g["turn"], 0.05, rng):
                options = ck.targets(g["board"], g["turn"], i, g.get("chain"))
                assert to in options and options[to] == cap
                ck._move(g, i, to, cap)


def test_бить_обязательно_и_бот_бьёт():
    b = board_with({cell("d4"): "b", cell("c3"): "w", cell("h8"): "w"})
    # Чёрная на d4 обязана бить белую на c3 → b2.
    assert ai.choose(b, ck.BLACK, 0.3) == [(cell("d4"), cell("b2"), cell("c3"))]


def test_серия_взятий_целиком():
    b = board_with({cell("a7"): "b", cell("b6"): "w", cell("d4"): "w", cell("h2"): "w"})
    path = ai.choose(b, ck.BLACK, 0.3)
    assert [cap for _, _, cap in path] == [cell("b6"), cell("d4")]


def test_не_отдаёт_шашку_даром():
    """Шаг на f4 ставит шашку под удар (белая e3 бьёт), шаг на h4 — нет."""
    b = board_with({cell("g5"): "b", cell("a7"): "b", cell("e3"): "w", cell("a1"): "w"})
    for seed in range(5):
        path = ai.choose(b, ck.BLACK, 0.3, random.Random(seed))
        assert path != [(cell("g5"), cell("f4"), None)]


def test_ходить_нечем_пустой_ход():
    b = board_with({cell("h4"): "b", cell("g3"): "w", cell("f2"): "w"})
    assert ai.moves(b, ck.BLACK) == []
    assert ai.choose(b, ck.BLACK, 0.3) == []


def test_укладывается_во_время():
    import time
    g = ck.new_game(id=1)
    started = time.monotonic()
    ai.choose(g["board"], ck.WHITE)
    assert time.monotonic() - started < ai.BUDGET + 1.0


# --- партия с ботом -------------------------------------------------------

USER = types.SimpleNamespace(id=7, first_name="Таня", last_name=None)


def bot_game():
    g = ck.new_game(id=1, chat_id=7)
    ck.seat_bot(g, USER)
    return g


def test_за_бота_ходить_нельзя():
    g = bot_game()
    g["turn"] = ck.BLACK
    assert ck.may_press(g, USER.id, private=True) == (False, "Сейчас думает ИИ")


def test_сдаётся_всегда_человек():
    g = bot_game()
    g["turn"] = ck.BLACK          # даже если нажал, пока бот думал
    assert ck.resign(g, USER, private=True)[0]
    assert g["result"] == ck.BLACK


def test_кнопка_ии_только_на_пустой_доске_в_личке():
    flat = lambda kb: [b.callback_data for row in kb.inline_keyboard for b in row]
    private = ck.new_game(id=5, chat_id=7)
    assert "ck_ai_5" in flat(ck.keyboard(private))
    group = ck.new_game(id=5, chat_id=-100)
    assert not any(d.startswith("ck_ai_") for d in flat(ck.keyboard(group)))
    started = bot_game()
    assert not any(d.startswith("ck_ai_") for d in flat(ck.keyboard(started)))
    started["finished"], started["result"] = True, ck.WHITE
    assert "ck_newai" in flat(ck.keyboard(started))


def test_ии_отвечает_сразу_и_пишет_свой_ход(monkeypatch):
    g = bot_game()
    g["msg_id"] = 1
    assert ck.take_turn(g, USER, cell("c3"), private=True)[0]
    assert ck.take_turn(g, USER, cell("d4"), private=True)[0]
    assert g["turn"] == ck.BLACK
    stored = {"g": dict(g)}

    async def load(game_id=None, inline_id=None):
        return dict(stored["g"])

    async def save(x):
        stored["g"] = dict(x)
        return True

    async def redraw(bot, x, private=False):
        pass

    monkeypatch.setattr(ck, "load", load)
    monkeypatch.setattr(ck, "save", save)
    monkeypatch.setattr(ck, "redraw", redraw)
    monkeypatch.setattr(ck, "BOT_PAUSE", 0)
    monkeypatch.setattr(ai, "BUDGET", 0.3)
    real = ai.analyse
    monkeypatch.setattr(ai, "analyse", lambda b, s: real(b, s, 0.3))
    asyncio.run(ck.bot_reply(None, g))
    after = stored["g"]
    assert after["turn"] == ck.WHITE and after["board"] != g["board"]
    assert ck.count(after["board"], ck.BLACK) == 12
    assert "🤖 Ход ИИ:" in ck.caption(after)


def test_уровней_нет_ии_всегда_играет_в_полную_силу():
    import inspect
    src = inspect.getsource(ai)
    assert "LEVELS" not in src and "NOISE" not in src
    flat = [b.text for row in ck.keyboard(ck.new_game(id=5, chat_id=7)).inline_keyboard
            for b in row]
    assert "🤖 Играть с ИИ" in flat
    assert not any(t in flat for t in ("🤖 Лёгкий", "🤖 Средний", "🤖 Сильный"))


def test_нотация_и_оценка():
    assert ai.notation([(cell("c3"), cell("d4"), None)]) == "c3–d4"
    assert ai.notation([(cell("a7"), cell("c5"), cell("b6")),
                        (cell("c5"), cell("e3"), cell("d4"))]) == "a7:c5:e3"
    assert ai.verdict(ai.WIN) == "ИИ видит выигрыш"
    assert ai.verdict(0) == "позиция равная"
    assert ai.verdict(-200) == "перевес у вас"
