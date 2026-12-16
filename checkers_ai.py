# checkers_ai.py — соперник-бот для шашек.
#
# Не языковая модель, а обычный перебор ходов с отсечением (альфа-бета):
# в шашках он сильнее любой болталки, отвечает за доли секунды, ничего
# не стоит и никогда не нарушает правил — правила те же функции, что
# проверяют ходы человека (checkers.captures, slides и т. д.).
#
# Ход здесь — целиком, вместе с серией взятий: [(откуда, куда, кого бьём)].
# Три уровня:
#   1 — лёгкий: смотрит на один ход вперёд и ошибается нарочно;
#   2 — средний: три полухода;
#   3 — сильный: углубляется, пока хватает времени (до ~1,5 с).
import random
import time

import checkers as ck

WIN = 100_000
LEVELS = {1: "лёгкий", 2: "средний", 3: "сильный"}
DEPTH = {1: 1, 2: 3, 3: 8}
BUDGET = {1: 0.2, 2: 0.8, 3: 1.5}      # секунд на ход
NOISE = {1: 90, 2: 8, 3: 0}            # случайность в оценке: лёгкий ошибается
QUIESCE = 6                            # сколько взятий досчитывать за горизонтом


class _Timeout(Exception):
    pass


def moves(board: str, side: str) -> list:
    """[(путь, доска после хода)] — все законные ходы стороны.

    Бить обязательно: если есть хоть одно взятие, тихих ходов нет. Серия
    взятий идёт до конца, сбитые стоят крестиком и снимаются в конце —
    ровно как в checkers._move.
    """
    out = []

    def chain(b, pos, path):
        nxt = ck.captures(b, pos)
        if not nxt:
            out.append((path, b.replace(ck.TAKEN, ck.EMPTY)))
            return
        for land, cap in nxt:
            chain(ck.apply_jump(b, pos, land, cap), land, path + [(pos, land, cap)])

    mine = [i for i in range(64) if ck.side_of(board[i]) == side]
    for i in mine:
        for land, cap in ck.captures(board, i):
            chain(ck.apply_jump(board, i, land, cap), land, [(i, land, cap)])
    if out:
        return out
    for i in mine:
        for to in ck.slides(board, i):
            cells = list(board)
            cells[to] = ck._promote(cells[i], to)
            cells[i] = ck.EMPTY
            out.append(([(i, to, None)], "".join(cells)))
    return out


def evaluate(board: str, side: str) -> int:
    """Оценка позиции с точки зрения side: шашка 100, дамка 300, плюс
    продвижение к дамочному полю и центр."""
    score = 0
    for i, ch in enumerate(board):
        who = ck.side_of(ch)
        if not who:
            continue
        r, c = divmod(i, 8)
        if ck.is_king(ch):
            value = 300
        else:
            ahead = (7 - r) if who == ck.WHITE else r
            value = 100 + ahead * 4
            if (who == ck.WHITE and r == 7) or (who == ck.BLACK and r == 0):
                value += 6            # задний ряд держит оборону от дамок
        if 2 <= c <= 5 and 2 <= r <= 5:
            value += 5
        score += value if who == side else -value
    return score


def _search(board, side, depth, alpha, beta, deadline, q=QUIESCE):
    if time.monotonic() > deadline:
        raise _Timeout
    options = moves(board, side)
    if not options:
        return -WIN - depth           # ходить нечем — проигрыш, и чем раньше, тем хуже
    capturing = options[0][0][0][2] is not None
    if depth <= 0:
        # За горизонтом досчитываем только взятия: иначе бот отдаст
        # шашку, не увидев ответного удара на следующем полуходе.
        if not capturing or q <= 0:
            return evaluate(board, side)
    best = -WIN * 2
    for _, after in options:
        score = -_search(after, ck.other(side), depth - 1, -beta, -alpha,
                         deadline, q - 1 if depth <= 0 else q)
        if score > best:
            best = score
        if best > alpha:
            alpha = best
        if alpha >= beta:
            break
    return best


def choose(board: str, side: str, level: int = 2, rng=random) -> list:
    """Лучший ход для side: путь [(откуда, куда, кого бьём)]."""
    options = moves(board, side)
    if not options:
        return []
    if len(options) == 1:
        return options[0][0]
    level = level if level in LEVELS else 2
    deadline = time.monotonic() + BUDGET[level]
    order = list(options)
    rng.shuffle(order)                # равные ходы — каждый раз разные
    best_path = order[0][0]
    for depth in range(1, DEPTH[level] + 1):
        try:
            scored = []
            alpha = -WIN * 2
            for path, after in order:
                # Без шума можно сужать окно: худшие ходы отсекаются, лучший
                # считается точно. С шумом нужны точные оценки всех.
                low = alpha if not NOISE[level] else -WIN * 2
                score = -_search(after, ck.other(side), depth - 1, -WIN * 2, -low,
                                 deadline)
                alpha = max(alpha, score)
                scored.append((score + rng.randint(-NOISE[level], NOISE[level]),
                               path, after))
        except _Timeout:
            break                     # глубина не досчитана — берём прошлую
        scored.sort(key=lambda x: -x[0])
        best_path = scored[0][1]
        # Лучший ход прошлой глубины смотрим первым: отсечение работает лучше.
        order = [(p, a) for _, p, a in scored]
        if scored[0][0] >= WIN:
            break                     # нашёлся выигрыш — глубже незачем
    return best_path
