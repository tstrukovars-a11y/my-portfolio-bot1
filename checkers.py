# checkers.py — русские шашки на одном поле, прямо в переписке.
#
# Устроено как крестики-нолики (xo.py): поле — кнопки в сообщении,
# состояние — в базе, в группе играют двое, в личке человек ходит за
# обоих. Белые ходят первыми, поэтому первый, кто нажал белую шашку,
# садится за белых, следующий — за чёрных.
#
# ПРАВИЛА — РУССКИЕ, и в них три места, где легко ошибиться:
#
# 1. Бить обязательно. Если хоть одна шашка может бить, тихий ход
#    запрещён — и бот говорит об этом, а не молча не даёт выбрать.
# 2. Бой продолжается той же шашкой, пока есть кого бить. Сбитые снимаются
#    в конце хода, а до тех пор стоят крестиком: через них нельзя
#    перепрыгнуть второй раз («турецкий удар»).
# 3. Дамка ходит и бьёт на любое расстояние. Шашка, дошедшая до края
#    посреди боя, становится дамкой сразу и бьёт дальше уже как дамка.
#    Если после взятия дамка может встать на поле, откуда бьёт дальше, —
#    она обязана встать туда.
#
# ЧАСЫ — как шахматные: у каждого 10 минут на всю партию, и тикают они
# только в свой ход. Сходил — твои часы встали с тем, что осталось,
# пошли часы соперника. Кончилось время — проиграл. Бой одной шашкой и
# выбор шашки — один ход.
#
# Часы идут, только когда за доской двое живых игроков: в личке человек
# ходит за обоих и играет сам с собой, а пока второй не сел, торопить
# некого. Секунды сами в сообщении не бегут — Телеграм ограничивает
# правки, — поэтому время обновляется при каждом ходе и ещё на минуте,
# 30 и 10 секундах до конца у того, кто думает.
#
# СОПЕРНИК-ИИ — в личке можно сыграть с ИИ (checkers_ai.py). Он один и
# всегда играет на победу: уровней и нарочных ошибок нет. Человек за
# белыми и ходит первым; ИИ разбирает позицию и отвечает сразу, в том же
# нажатии, а под доской пишет свой ход и как оценивает позицию. Часов в
# такой партии нет, как и в личке.
#
# Поле — строка из 64 знаков, сверху вниз, слева направо. Белые внизу:
# так их видят оба игрока, перевернуть доску в общем сообщении нельзя.
import asyncio
import html
import logging
import math
from datetime import datetime, timedelta, timezone

from aiogram import Router, F, Bot
from aiogram.types import (Message, CallbackQuery, InlineKeyboardMarkup,
                           InlineKeyboardButton)

import database

router = Router()

EMPTY, TAKEN = ".", "x"
WHITE, BLACK = "w", "b"
SIDE_NAME = {WHITE: "белые", BLACK: "чёрные"}
SIDE_GEN = {WHITE: "белых", BLACK: "чёрных"}

# Пустые клетки — пустые кнопки, и тёмные, и светлые. Пробовали
# коричневые квадраты и штриховку: и то и другое читалось как лишние
# фигуры. Доску задают сами шашки, а куда ходить — зелёные клетки.
LIGHT = "⠀"            # пустой знак Брайля: кнопке нельзя быть совсем без текста
FACE = {"w": "⚪", "b": "⚫", "W": "🤍", "B": "🖤",
        EMPTY: LIGHT, TAKEN: "✖️"}
PICKED = "🔘"
TARGET = "•"           # точка видна и там, где Телеграм не красит кнопки

# ЦВЕТ КЛЕТОК. Телеграм умеет красить кнопку только в три цвета —
# синий, зелёный, красный (поле style), — а остальные кнопки берут
# цвет темы телефона. Этого хватает на доску: тёмные поля синие,
# светлые обычные, а куда можно пойти — зелёные. Старые версии
# Телеграма цвет не покажут, и доска останется как была: шашки и
# точки на месте ходов.
DARK_STYLE = "primary"
GOAL_STYLE = "success"

DIRS = ((-1, -1), (-1, 1), (1, -1), (1, 1))
FORWARD = {WHITE: -1, BLACK: 1}
LAST_ROW = {WHITE: 0, BLACK: 7}
QUIET_DRAW = 30         # 15 ходов каждой стороны одними дамками без взятий
GAME_SECONDS = 10 * 60
WARN_AT = (60, 30, 10)  # на скольких секундах до конца перерисовать подпись


# =====================================================================
# ПРАВИЛА — без базы и без Телеграма
# =====================================================================

def dark(i: int) -> bool:
    r, c = divmod(i, 8)
    return (r + c) % 2 == 1


def start_board() -> str:
    cells = []
    for i in range(64):
        r = i // 8
        if not dark(i) or 3 <= r <= 4:
            cells.append(EMPTY)
        else:
            cells.append(BLACK if r <= 2 else WHITE)
    return "".join(cells)


def side_of(ch: str):
    if ch in "wW":
        return WHITE
    if ch in "bB":
        return BLACK
    return None


def is_king(ch: str) -> bool:
    return ch in "WB"


def other(side: str) -> str:
    return BLACK if side == WHITE else WHITE


def step(i: int, dr: int, dc: int):
    r, c = divmod(i, 8)
    r, c = r + dr, c + dc
    return r * 8 + c if 0 <= r < 8 and 0 <= c < 8 else None


def _promote(ch: str, cell: int) -> str:
    if ch == "w" and cell // 8 == LAST_ROW[WHITE]:
        return "W"
    if ch == "b" and cell // 8 == LAST_ROW[BLACK]:
        return "B"
    return ch


def jumps(board: str, i: int) -> list:
    """[(куда встать, кого бьём)] — одно взятие с клетки i."""
    ch = board[i]
    me = side_of(ch)
    out = []
    for dr, dc in DIRS:
        j = step(i, dr, dc)
        if is_king(ch):
            while j is not None and board[j] == EMPTY:
                j = step(j, dr, dc)
        # Бить можно только живую шашку соперника: сбитая в этом же
        # ходу (крестик) загораживает путь, но второй раз не бьётся.
        if j is None or side_of(board[j]) in (None, me):
            continue
        land = step(j, dr, dc)
        while land is not None and board[land] == EMPTY:
            out.append((land, j))
            if not is_king(ch):
                break
            land = step(land, dr, dc)
    return out


def apply_jump(board: str, i: int, land: int, cap: int) -> str:
    cells = list(board)
    ch = cells[i]
    cells[i] = EMPTY
    cells[cap] = TAKEN
    cells[land] = _promote(ch, land)
    return "".join(cells)


def captures(board: str, i: int) -> list:
    """Взятия с учётом правила дамки: можно бить дальше — вставай туда."""
    options = jumps(board, i)
    if not is_king(board[i]):
        return options
    by_victim = {}
    for land, cap in options:
        by_victim.setdefault(cap, []).append(land)
    out = []
    for cap, lands in by_victim.items():
        onward = [l for l in lands if jumps(apply_jump(board, i, l, cap), l)]
        out += [(l, cap) for l in (onward or lands)]
    return out


def slides(board: str, i: int) -> list:
    ch = board[i]
    me = side_of(ch)
    out = []
    for dr, dc in DIRS:
        if not is_king(ch) and dr != FORWARD[me]:
            continue
        j = step(i, dr, dc)
        while j is not None and board[j] == EMPTY:
            out.append(j)
            if not is_king(ch):
                break
            j = step(j, dr, dc)
    return out


def must_capture(board: str, side: str) -> bool:
    return any(side_of(board[i]) == side and captures(board, i)
               for i in range(64))


def targets(board: str, side: str, i: int, chain: bool = False) -> dict:
    """{куда: кого бьём или None} для шашки на клетке i."""
    if side_of(board[i]) != side:
        return {}
    caps = captures(board, i)
    if caps:
        return {land: cap for land, cap in caps}
    if chain or must_capture(board, side):
        return {}
    return {land: None for land in slides(board, i)}


def has_moves(board: str, side: str) -> bool:
    return any(targets(board, side, i) for i in range(64)
               if side_of(board[i]) == side)


def count(board: str, side: str) -> int:
    return sum(1 for ch in board if side_of(ch) == side)


def _end_turn(g: dict):
    g["sel"], g["chain"] = -1, False
    g["turn"] = other(g["turn"])
    if not has_moves(g["board"], g["turn"]):
        g["finished"] = True
        g["result"] = other(g["turn"])
    elif g.get("quiet", 0) >= QUIET_DRAW:
        g["finished"] = True
        g["result"] = "draw"


def _move(g: dict, i: int, to: int, cap):
    board = g["board"]
    was_king = is_king(board[i])
    if cap is None:
        cells = list(board)
        cells[to] = _promote(cells[i], to)
        cells[i] = EMPTY
        g["board"] = "".join(cells)
        g["quiet"] = g.get("quiet", 0) + 1 if was_king else 0
        _end_turn(g)
        return
    board = apply_jump(board, i, to, cap)
    g["board"] = board
    g["quiet"] = 0
    if captures(board, to):
        # Бой не окончен: та же шашка, и выбрать другую нельзя.
        g["sel"], g["chain"] = to, True
        return
    g["board"] = board.replace(TAKEN, EMPTY)
    _end_turn(g)


def press(g: dict, cell: int):
    """(получилось ли, что сказать). Меняет g на месте."""
    board, side = g["board"], g["turn"]
    sel = g.get("sel", -1)
    if sel is not None and sel >= 0:
        options = targets(board, side, sel, g.get("chain"))
        if cell in options:
            _move(g, sel, cell, options[cell])
            return True, ""
        if g.get("chain"):
            return False, "Бой не закончен — бейте дальше этой же шашкой"
        if cell == sel:
            g["sel"] = -1
            return True, ""
    if side_of(board[cell]) == side:
        if targets(board, side, cell):
            g["sel"] = cell
            return True, ""
        if must_capture(board, side):
            return False, "Бить обязательно — выберите шашку, которая бьёт"
        return False, "Этой шашке некуда ходить"
    if side_of(board[cell]):
        return False, f"Сейчас ходят {SIDE_NAME[side]}"
    return False, "Сначала нажмите свою шашку"


# =====================================================================
# ПОЛЕ И ПОДПИСЬ
# =====================================================================

def new_game(**extra) -> dict:
    g = {"board": start_board(), "turn": WHITE, "sel": -1, "chain": False,
         "quiet": 0, "finished": False, "result": None,
         "w_id": None, "w_name": None, "b_id": None, "b_name": None,
         "deadline": None, "timeout": False,
         "w_left": GAME_SECONDS, "b_left": GAME_SECONDS, "ai": 0}
    g.update(extra)
    return g


def keyboard(g: dict = None, inline: bool = False) -> InlineKeyboardMarkup:
    g = g or new_game()
    board = g["board"]
    sel = g.get("sel", -1)
    goals = (targets(board, g["turn"], sel, g.get("chain"))
             if sel is not None and sel >= 0 and not g.get("finished") else {})
    rows = []
    for r in range(8):
        line = []
        for c in range(8):
            i = r * 8 + c
            if not dark(i):
                face = LIGHT
            elif i == sel and not g.get("finished"):
                face = PICKED
            elif i in goals:
                face = TARGET
            else:
                face = FACE[board[i]]
            data = f"cki_{i}" if inline else f"ck_{g['id']}_{i}"
            style = (None if not dark(i) else
                     GOAL_STYLE if i in goals else DARK_STYLE)
            line.append(InlineKeyboardButton(text=face, callback_data=data,
                                             style=style))
        rows.append(line)
    if g.get("finished"):
        if not inline and g.get("ai"):
            rows.append([InlineKeyboardButton(
                text="🔁 Реванш с ИИ", callback_data="ck_newai")])
        if not inline:
            rows.append([InlineKeyboardButton(text="🔁 Ещё партию",
                                              callback_data="ck_new")])
            import xo
            rows.append(xo.invite_row())
    elif (not inline and (g.get("chat_id") or 0) > 0 and not g.get("ai")
          and board == start_board()):
        rows.append([InlineKeyboardButton(text="🤖 Играть с ИИ",
                                          callback_data=f"ck_ai_{g['id']}")])
    if not g.get("finished") and (g.get("w_id") or g.get("b_id") or board != start_board()):
        rows.append([InlineKeyboardButton(
            text="🏳 Сдаться",
            callback_data="cki_r" if inline else f"ck_{g['id']}_r")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _who(g: dict) -> str:
    w = html.escape(g.get("w_name") or "—")
    b = html.escape(g.get("b_name") or "—")
    return f"{FACE['w']} {w}   {FACE['b']} {b}"


def caption(g: dict = None, now: datetime = None) -> str:
    g = g or new_game()
    board = g["board"]
    lines = [f"{FACE['w']}{FACE['b']} <b>Шашки</b>", "", _who(g),
             f"<i>На доске: белых {count(board, WHITE)}, чёрных {count(board, BLACK)}</i>",
             ""]
    result = g.get("result")
    if g.get("finished"):
        if result == "draw":
            lines.append("🤝 Ничья: пятнадцать ходов одними дамками без взятий.")
        else:
            name = g.get(f"{result}_name") or SIDE_NAME[result].capitalize()
            how = (" — соперник сдался" if g.get("resigned")
                   else " — у соперника вышло время" if g.get("timeout")
                   else "" if not count(board, other(result))
                   else " — соперник заперт, ходить некуда")
            lines.append(f"🏆 Выиграл {FACE[result]} {html.escape(name)}{how}")
    elif not g.get("w_id") and board == start_board():
        lines.append("Белые ходят первыми. Нажмите белую шашку — станете белыми."
                     + ("\nИли сыграйте с ИИ — кнопка под доской."
                        if (g.get("chat_id") or 0) > 0 else ""))
    elif g.get("chain"):
        lines.append("Бой не окончен — бейте дальше той же шашкой.")
    elif g.get("ai") and g["turn"] == BLACK:
        lines.append("🤖 ИИ разбирает позицию…")
    else:
        side = g["turn"]
        seat = g.get(f"{side}_id")
        lines.append(f"Ход {SIDE_GEN[side]} {FACE[side]}"
                     + ("" if seat or side == WHITE
                        else " — второй игрок, нажмите чёрную шашку"))
        if must_capture(board, side):
            lines.append("Есть взятие — бить обязательно.")
    note = NOTES.get(g.get("id")) if g.get("ai") else None
    if note:
        lines += ["", note]
    clock = clock_line(g, now)
    if clock:
        lines += ["", clock]
    lines += ["", "<i>Нажмите шашку, потом зелёную клетку. "
                  f"{FACE['W']}{FACE['B']} — дамки.</i>"]
    return "\n".join(lines)


# =====================================================================
# КТО ХОДИТ
# =====================================================================

def may_press(g: dict, user_id: int, private: bool):
    """(можно ли, что сказать). В личке человек ходит за обоих."""
    if g.get("finished"):
        return False, "Партия уже закончена"
    if g.get("ai") and g["turn"] == BLACK:
        return False, "Сейчас думает ИИ"
    if private:
        return True, ""
    side = g["turn"]
    seat, rival = g.get(f"{side}_id"), g.get(f"{other(side)}_id")
    if seat is None:
        if user_id == rival:
            return False, "Ждём второго игрока — пусть нажмёт свою шашку"
        return True, ""
    if user_id == seat:
        return True, ""
    if user_id == rival:
        return False, "Сейчас не ваш ход"
    return False, "Партия уже занята — дождитесь следующей"


def _name(user) -> str:
    name = (user.first_name or "").strip() or "Игрок"
    if user.last_name:
        name = f"{name} {user.last_name.strip()}"
    return name[:32]


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def bank(g: dict, side: str) -> float:
    """Сколько у стороны было на начало её хода."""
    left = g.get(f"{side}_left")
    return GAME_SECONDS if left is None else float(left)


def remaining(g: dict, side: str, now: datetime = None) -> float:
    """Сколько у стороны сейчас: у думающего — до срока, у другого — запас."""
    if side == g["turn"] and g.get("deadline") and not g.get("finished"):
        return max(0.0, (g["deadline"] - (now or utcnow())).total_seconds())
    return bank(g, side)


def mmss(seconds: float) -> str:
    seconds = max(0, math.ceil(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"


def clock_line(g: dict, now: datetime = None) -> str:
    """⏱ ⚪ 9:41 ◀   ⚫ 10:00 — у чьих часов стрелка, тот и думает."""
    private = (g.get("chat_id") or 0) > 0
    if private or not (g.get("w_id") or g.get("b_id")):
        return ""
    parts = []
    for side in (WHITE, BLACK):
        running = (side == g["turn"] and g.get("deadline")
                   and not g.get("finished"))
        parts.append(f"{FACE[side]} {mmss(remaining(g, side, now))}"
                     + (" ◀" if running else ""))
    return "⏱ " + "   ".join(parts)


def arm(g: dict, now: datetime, private: bool):
    """Пустить часы того, чей ход, — если за доской есть кого торопить."""
    side = g["turn"]
    if g.get("finished") or private or not g.get(f"{side}_id"):
        g["deadline"] = None
    else:
        g["deadline"] = now + timedelta(seconds=bank(g, side))


def stop(g: dict, side: str, now: datetime):
    """Остановить часы стороны: остаток уходит в её запас."""
    if g.get("deadline"):
        g[f"{side}_left"] = max(0.0, (g["deadline"] - now).total_seconds())
    g["deadline"] = None


def flag(g: dict, now: datetime) -> bool:
    """Время вышло — тот, чей ход, проиграл. True, если так и случилось."""
    if g.get("finished") or not g.get("deadline") or now < g["deadline"]:
        return False
    g[f"{g['turn']}_left"] = 0
    g.update(finished=True, result=other(g["turn"]), timeout=True,
             deadline=None, sel=-1, chain=False)
    g["board"] = g["board"].replace(TAKEN, EMPTY)
    return True


def take_turn(g: dict, user, cell: int, private: bool, now: datetime = None):
    """Одно нажатие целиком: часы, права, ход, место за доской."""
    now = now or utcnow()
    if flag(g, now):
        return True, "Время на ход вышло"
    if not dark(cell):
        return False, ""
    allowed, why = may_press(g, user.id, private)
    if not allowed:
        return False, why
    side = g["turn"]
    done, why = press(g, cell)
    if not done:
        return done, why
    if not private and not g.get(f"{side}_id"):
        g[f"{side}_id"], g[f"{side}_name"] = user.id, _name(user)
    # Выбор шашки и бой той же шашкой — один ход: часы идут как шли.
    # Сменилась очередь — свои встали, пошли чужие. Только сел — пошли.
    if g["turn"] != side or g.get("finished"):
        stop(g, side, now)
        arm(g, now, private)
    elif not g.get("deadline"):
        arm(g, now, private)
    return done, why


def resign(g: dict, user, private: bool, now: datetime = None):
    if g.get("finished"):
        return False, "Партия уже закончена"
    if g.get("ai"):
        loser = WHITE
    elif private:
        loser = g["turn"]
    elif user.id == g.get("w_id"):
        loser = WHITE
    elif user.id == g.get("b_id"):
        loser = BLACK
    else:
        return False, "Сдаться может только игрок"
    stop(g, g["turn"], now or utcnow())
    g.update(finished=True, result=other(loser), resigned=True, sel=-1,
             chain=False)
    return True, ""


# =====================================================================
# БАЗА
# =====================================================================

FIELDS = ("id, chat_id, inline_id, board, turn, sel, chain, quiet, "
          "w_id, w_name, b_id, b_name, finished, result, resigned, "
          "deadline, timeout, msg_id, w_left, b_left, ai")

# Часы появились позже доски: старые таблицы дополняются при старте.
NEW_COLUMNS = ("deadline TIMESTAMP", "timeout BOOLEAN DEFAULT FALSE",
               "msg_id BIGINT", f"w_left REAL DEFAULT {GAME_SECONDS}",
               f"b_left REAL DEFAULT {GAME_SECONDS}", "ai INT DEFAULT 0")


async def ensure_table():
    pool = await database.get_pool()
    if not pool:
        return
    async with pool.acquire() as conn:
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {database.SCHEMA}.checkers_games (
            id SERIAL PRIMARY KEY,
            chat_id BIGINT, inline_id TEXT,
            board TEXT NOT NULL, turn TEXT NOT NULL DEFAULT 'w',
            sel INT DEFAULT -1, chain BOOLEAN DEFAULT FALSE, quiet INT DEFAULT 0,
            w_id BIGINT, w_name TEXT, b_id BIGINT, b_name TEXT,
            finished BOOLEAN DEFAULT FALSE, result TEXT,
            resigned BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
        for column in NEW_COLUMNS:
            await conn.execute(
                f"ALTER TABLE {database.SCHEMA}.checkers_games "
                f"ADD COLUMN IF NOT EXISTS {column}")


async def create(chat_id: int = None, inline_id: str = None):
    try:
        await ensure_table()
        pool = await database.get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"""INSERT INTO {database.SCHEMA}.checkers_games
                    (chat_id, inline_id, board) VALUES ($1, $2, $3)
                    RETURNING {FIELDS}""", chat_id, inline_id, start_board())
        return dict(row) if row else None
    except Exception as e:
        logging.error(f"Шашки: доска не создалась: {e}")
        return None


async def load(game_id: int = None, inline_id: str = None):
    try:
        pool = await database.get_pool()
        async with pool.acquire() as conn:
            if inline_id:
                row = await conn.fetchrow(
                    f"SELECT {FIELDS} FROM {database.SCHEMA}.checkers_games "
                    f"WHERE inline_id = $1", inline_id)
            else:
                row = await conn.fetchrow(
                    f"SELECT {FIELDS} FROM {database.SCHEMA}.checkers_games "
                    f"WHERE id = $1", game_id)
        return dict(row) if row else None
    except Exception as e:
        logging.error(f"Шашки: доска не читается: {e}")
        return None


async def save(g: dict) -> bool:
    try:
        pool = await database.get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"""UPDATE {database.SCHEMA}.checkers_games
                    SET board=$1, turn=$2, sel=$3, chain=$4, quiet=$5,
                        w_id=$6, w_name=$7, b_id=$8, b_name=$9,
                        finished=$10, result=$11, resigned=$12,
                        deadline=$13, timeout=$14, msg_id=$15,
                        w_left=$16, b_left=$17, ai=$18
                    WHERE id=$19""",
                g["board"], g["turn"], g.get("sel", -1), bool(g.get("chain")),
                g.get("quiet", 0), g.get("w_id"), g.get("w_name"),
                g.get("b_id"), g.get("b_name"), bool(g.get("finished")),
                g.get("result"), bool(g.get("resigned")), g.get("deadline"),
                bool(g.get("timeout")), g.get("msg_id"),
                bank(g, WHITE), bank(g, BLACK), int(g.get("ai") or 0), g["id"])
        return True
    except Exception as e:
        logging.error(f"Шашки: ход не сохранился: {e}")
        return False


# =====================================================================
# ТЕЛЕГРАМ
# =====================================================================

async def redraw(bot: Bot, g: dict, private: bool = False):
    """Перерисовать доску там, где она висит: в чате или в чужом чате."""
    inline = bool(g.get("inline_id"))
    markup = keyboard(g, inline=inline)
    await _finish_row(g, markup)
    try:
        if inline:
            await bot.edit_message_text(inline_message_id=g["inline_id"],
                                        text=caption(g), reply_markup=markup)
        elif g.get("chat_id") and g.get("msg_id"):
            await bot.edit_message_text(chat_id=g["chat_id"], message_id=g["msg_id"],
                                        text=caption(g) + tail(g, private),
                                        reply_markup=markup)
    except Exception as e:
        logging.info(f"Шашки: часы не перерисовались: {e}")


async def watch(bot: Bot, game_id: int, deadline: datetime):
    """Часы одного хода: правка подписи на 10 и 5 секундах, потом флажок.

    Каждый раз доска перечитывается: если ход уже сделан, у неё другой
    срок — и эти часы молча уходят, их место заняли новые.
    """
    for mark in WARN_AT + (0,):
        wait = (deadline - timedelta(seconds=mark) - utcnow()).total_seconds()
        if wait < 0 and mark:
            continue        # эта отметка уже позади: у игрока меньше минуты
        if wait > 0:
            await asyncio.sleep(wait)
        g = await load(game_id=game_id)
        if not g or g.get("finished") or g.get("deadline") != deadline:
            return
        if mark == 0:
            if flag(g, utcnow()) and await save(g):
                await redraw(bot, g)
            return
        await redraw(bot, g)


def start_clock(bot: Bot, g: dict, before):
    if g.get("deadline") and g["deadline"] != before:
        asyncio.create_task(watch(bot, g["id"], g["deadline"]))


async def resume(bot: Bot):
    """После перезапуска — снова завести часы у идущих партий.

    Часы живут в памяти процесса; без этого деплой посреди партии
    оставил бы ход без срока, а тот, кто думает, — без проигрыша.
    """
    await asyncio.sleep(5)
    try:
        await ensure_table()
        pool = await database.get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT id, deadline FROM {database.SCHEMA}.checkers_games "
                f"WHERE NOT finished AND deadline IS NOT NULL")
        for row in rows:
            asyncio.create_task(watch(bot, row["id"], row["deadline"]))
    except Exception as e:
        logging.warning(f"Шашки: часы после перезапуска не завелись: {e}")


PRIVATE_TAIL = ("\n\n<i>Здесь вы ходите за обоих. Чтобы сыграть с живым "
                "соперником — кнопка ниже или /шашки в группе.</i>")
AI_TAIL = "\n\n<i>Вы — белые и ходите первыми, ИИ — чёрные.</i>"


def tail(g: dict, private: bool) -> str:
    if not private or g.get("finished"):
        return ""
    return AI_TAIL if g.get("ai") else PRIVATE_TAIL


def seat_bot(g: dict, user):
    g.update(ai=1, w_id=user.id, w_name=_name(user), b_id=None, b_name="🤖 ИИ")


async def _open(target, chat_id: int, private: bool, user=None, level: int = 0):
    g = await create(chat_id=chat_id)
    if not g:
        await target.answer("Доска не создалась — база не отвечает.")
        return
    if level and private and user:
        seat_bot(g, user)
    markup = keyboard(g)
    if private and not g.get("ai"):
        import xo
        markup.inline_keyboard.append(xo.invite_row())
    sent = await target.answer(caption(g) + tail(g, private), reply_markup=markup)
    # Номер сообщения нужен часам: они правят доску без нажатия.
    g["msg_id"] = sent.message_id
    await save(g)


@router.message(F.text.regexp(r"^/(шашки|checkers|shashki)(@\w+)?(\s|$)"))
async def start_game(message: Message):
    await _open(message, message.chat.id, message.chat.type == "private")


@router.callback_query(F.data == "ck_open")
async def open_from_menu(call: CallbackQuery):
    await call.answer()
    await _open(call.message, call.message.chat.id,
                call.message.chat.type == "private")


@router.callback_query(F.data == "ck_new")
async def again(call: CallbackQuery):
    await call.answer("Новая доска")
    await _open(call.message, call.message.chat.id,
                call.message.chat.type == "private")


@router.callback_query(F.data.regexp(r"^ck_newai(_[123])?$"))
async def again_with_bot(call: CallbackQuery):
    await call.answer("Реванш")
    await _open(call.message, call.message.chat.id, call.message.chat.type == "private",
                user=call.from_user, level=1)


@router.callback_query(F.data.regexp(r"^ck_ai_\d+(_[123])?$"))
async def play_bot(call: CallbackQuery):
    """Пустая доска в личке → партия с ИИ."""
    raw_id = call.data.split("_")[2]
    g = await load(game_id=int(raw_id))
    if not g or call.message.chat.type != "private" or g.get("ai") \
            or g.get("finished") or g["board"] != start_board():
        await call.answer("Партия уже идёт — начните новую: /шашки", show_alert=True)
        return
    seat_bot(g, call.from_user)
    g["msg_id"] = call.message.message_id
    if not await save(g):
        await call.answer("Не сохранилось, нажмите ещё раз", show_alert=True)
        return
    await call.answer("Играем! Ваш ход")
    try:
        await call.message.edit_text(caption(g) + tail(g, True), reply_markup=keyboard(g))
    except Exception as e:
        logging.info(f"Шашки: доска не перерисовалась: {e}")


THINKING = set()        # партии, где ИИ сейчас считает ход
NOTES = {}              # id партии → строка о последнем ходе ИИ (в памяти)
BOT_PAUSE = 0.7         # чтобы ответ не появлялся раньше, чем глаз увидит свой ход


async def bot_reply(bot: Bot, g: dict):
    """Ход бота: считаем в отдельном потоке, применяем теми же правилами."""
    if g["id"] in THINKING:
        return
    THINKING.add(g["id"])
    try:
        import checkers_ai
        started = asyncio.get_running_loop().time()
        path, score, depth = await asyncio.to_thread(checkers_ai.analyse,
                                                     g["board"], BLACK)
        left = BOT_PAUSE - (asyncio.get_running_loop().time() - started)
        if left > 0:
            await asyncio.sleep(left)
        fresh = await load(game_id=g["id"])
        if not fresh or fresh.get("finished") or fresh["turn"] != BLACK \
                or fresh["board"] != g["board"]:
            return          # пока считали, партию сдали или доску поменяли
        g = fresh
        for i, to, cap in path:
            _move(g, i, to, cap)
        if path:
            why = (f"{checkers_ai.verdict(score)}, глубина расчёта {depth}"
                   if depth else "ход единственный")
            NOTES[g["id"]] = f"🤖 Ход ИИ: <b>{checkers_ai.notation(path)}</b> · {why}"
        if not path:        # ходить нечем — такого быть не должно: _end_turn уже решил
            g.update(finished=True, result=WHITE)
        if await save(g):
            await redraw(bot, g, private=True)
    except Exception as e:
        logging.error(f"Шашки: бот не сходил: {e}")
    finally:
        THINKING.discard(g["id"])


async def _finish_row(g: dict, markup: InlineKeyboardMarkup):
    if g.get("finished"):
        import xo
        more = await xo.more_games_row()
        if more:
            markup.inline_keyboard.append(more)


@router.callback_query(F.data.regexp(r"^ck_\d+_(\d+|r)$"))
async def move(call: CallbackQuery, bot: Bot):
    _, raw_id, what = call.data.split("_")
    g = await load(game_id=int(raw_id))
    if not g:
        await call.answer("Эту доску уже не найти — начните новую: /шашки",
                          show_alert=True)
        return
    private = call.message.chat.type == "private"
    g["msg_id"] = call.message.message_id
    before = g.get("deadline")
    if g.get("ai") and g["turn"] == BLACK and not g.get("finished") and what != "r":
        # Ход бота не дошёл (перезапуск посреди счёта) — досчитать сейчас.
        await call.answer("Бот думает…")
        if g["id"] not in THINKING:
            await bot_reply(bot, g)
        return
    if what == "r":
        done, why = resign(g, call.from_user, private)
    else:
        done, why = take_turn(g, call.from_user, int(what), private)
    if not done:
        await call.answer(why)
        return
    if not await save(g):
        await call.answer("Ход не сохранился, нажмите ещё раз", show_alert=True)
        return
    start_clock(bot, g, before)
    markup = keyboard(g)
    await _finish_row(g, markup)
    try:
        await call.message.edit_text(caption(g) + tail(g, private), reply_markup=markup)
    except Exception as e:
        logging.info(f"Шашки: доска не перерисовалась: {e}")
    await call.answer()
    if g.get("ai") and g["turn"] == BLACK and not g.get("finished"):
        await bot_reply(bot, g)


@router.callback_query(F.data.regexp(r"^cki_(\d+|r)$"), F.inline_message_id)
async def inline_move(call: CallbackQuery, bot: Bot):
    """Доска, отправленная в чужой чат через @имя_бота."""
    inline_id = call.inline_message_id
    g = await load(inline_id=inline_id) or await create(inline_id=inline_id)
    if not g:
        await call.answer("Доска не создалась — попробуйте ещё раз", show_alert=True)
        return
    what = call.data.split("_")[1]
    before = g.get("deadline")
    if what == "r":
        done, why = resign(g, call.from_user, private=False)
    else:
        done, why = take_turn(g, call.from_user, int(what), private=False)
    if not done:
        await call.answer(why)
        return
    if not await save(g):
        await call.answer("Ход не сохранился, нажмите ещё раз", show_alert=True)
        return
    start_clock(bot, g, before)
    markup = keyboard(g, inline=True)
    await _finish_row(g, markup)
    try:
        await bot.edit_message_text(inline_message_id=inline_id,
                                    text=caption(g), reply_markup=markup)
    except Exception as e:
        logging.info(f"Шашки в чужом чате не перерисовались: {e}")
    await call.answer()
