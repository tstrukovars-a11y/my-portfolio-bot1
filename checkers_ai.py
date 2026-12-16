# checkers_ai.py — соперник-ИИ для шашек. Всегда играет на победу.
#
# Не языковая модель, а перебор ходов с отсечением (альфа-бета), как в
# шахматных программах: в шашках он сильнее любой болталки, отвечает за
# секунды и никогда не нарушает правил — правила те же функции, что
# проверяют ходы человека (checkers.captures, slides и т. д.).
#
# Каждый ход разбирается заново: ИИ углубляется полуход за полуходом,
# пока хватает времени, запоминает уже посчитанные позиции (таблица
# перестановок) и за горизонтом досчитывает все взятия — иначе отдал бы
# шашку, не увидев ответного удара. Нарочных ошибок нет: из равных по
# силе ходов выбирается случайный, только чтобы партии не повторялись.
#
# Ход — целиком, вместе с серией взятий: [(откуда, куда, кого бьём)].
import random
import time

import checkers as ck

WIN = 100_000
BUDGET = 2.5            # секунд на ход
MAX_DEPTH = 30
QUIESCE = 8             # сколько взятий досчитывать за горизонтом
EXACT, LOWER, UPPER = 0, 1, 2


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
        # Больше взятий — раньше: так отсечение срабатывает быстрее.
        out.sort(key=lambda m: -len(m[0]))
        return out
    for i in mine:
        for to in ck.slides(board, i):
            cells = list(board)
            cells[to] = ck._promote(cells[i], to)
            cells[i] = ck.EMPTY
            out.append(([(i, to, None)], "".join(cells)))
    return out


def evaluate(board: str, side: str) -> int:
    """Оценка позиции с точки зрения side.

    Шашка 100, дамка 320. Шашке — бонус за продвижение (ближе к дамке),
    за центр и за прикрытие сзади; заднему ряду — за то, что не пускает
    в дамки. Когда фигур мало, перевес в материале весит больше: размен
    при перевесе — путь к выигрышу.
    """
    mine = theirs = 0
    material = {ck.WHITE: 0, ck.BLACK: 0}
    for i, ch in enumerate(board):
        who = ck.side_of(ch)
        if not who:
            continue
        r, c = divmod(i, 8)
        if ck.is_king(ch):
            value = 320
            if 1 <= c <= 6 and 1 <= r <= 6:
                value += 10              # дамка в углу почти ничего не держит
        else:
            ahead = (7 - r) if who == ck.WHITE else r
            value = 100 + ahead * ahead
            if (who == ck.WHITE and r == 7) or (who == ck.BLACK and r == 0):
                value += 12
            if 2 <= c <= 5:
                value += 4
            back = r + (1 if who == ck.WHITE else -1)
            if 0 <= back < 8:
                for dc in (-1, 1):
                    if 0 <= c + dc < 8 and ck.side_of(board[back * 8 + c + dc]) == who:
                        value += 3       # прикрыта — так просто не съесть
        material[who] += value
    mine, theirs = material[side], material[ck.other(side)]
    total = mine + theirs
    score = mine - theirs
    if total and score:
        score += score * 1200 // (total + 400)   # перевес растёт, когда фигур мало
    return score


class Engine:
    """Один разбор хода: таблица позиций живёт, пока ИИ думает над ходом."""

    def __init__(self, deadline: float):
        self.deadline = deadline
        self.table = {}
        self.nodes = 0

    def search(self, board, side, depth, alpha, beta, q=QUIESCE):
        self.nodes += 1
        if self.nodes & 1023 == 0 and time.monotonic() > self.deadline:
            raise _Timeout
        key = (board, side)
        hit = self.table.get(key)
        if hit and hit[0] >= depth:
            _, flag, value, _ = hit
            if flag == EXACT:
                return value
            if flag == LOWER and value >= beta:
                return value
            if flag == UPPER and value <= alpha:
                return value
        options = moves(board, side)
        if not options:
            return -WIN - depth          # ходить нечем — проигрыш; позже — лучше
        capturing = options[0][0][0][2] is not None
        if depth <= 0 and (not capturing or q <= 0):
            return evaluate(board, side)
        if hit and hit[3] is not None:   # лучший ход прошлого раза — первым
            options.sort(key=lambda m: m[1] != hit[3])
        start = alpha
        best, best_board = -WIN * 2, None
        for _, after in options:
            score = -self.search(after, ck.other(side), depth - 1, -beta, -alpha,
                                 q - 1 if depth <= 0 else q)
            if score > best:
                best, best_board = score, after
            alpha = max(alpha, best)
            if alpha >= beta:
                break
        flag = UPPER if best <= start else LOWER if best >= beta else EXACT
        self.table[key] = (depth, flag, best, best_board)
        return best


def analyse(board: str, side: str, budget: float = BUDGET, rng=random):
    """(лучший ход, оценка для side, глубина расчёта).

    Ход — путь [(откуда, куда, кого бьём)]; пустой, если ходить нечем.
    """
    options = moves(board, side)
    if not options:
        return [], -WIN, 0
    if len(options) == 1:
        return options[0][0], 0, 0
    engine = Engine(time.monotonic() + budget)
    order = list(options)
    rng.shuffle(order)                   # равные ходы — каждый раз разные
    best_path, best_score, reached = order[0][0], 0, 0
    for depth in range(1, MAX_DEPTH + 1):
        try:
            scored = []
            alpha = -WIN * 2
            for path, after in order:
                score = -engine.search(after, ck.other(side), depth - 1,
                                       -WIN * 2, -alpha)
                alpha = max(alpha, score)
                scored.append((score, path, after))
        except _Timeout:
            break                        # глубина не досчитана — верим прошлой
        scored.sort(key=lambda x: -x[0])
        best_score, best_path, _ = scored[0]
        reached = depth
        order = [(p, a) for _, p, a in scored]
        if abs(best_score) >= WIN:
            break                        # исход уже ясен — глубже незачем
    return best_path, best_score, reached


def choose(board: str, side: str, budget: float = BUDGET, rng=random) -> list:
    return analyse(board, side, budget, rng)[0]


def verdict(score: int) -> str:
    """Оценка позиции словами — с точки зрения ИИ."""
    if score >= WIN:
        return "ИИ видит выигрыш"
    if score <= -WIN:
        return "ИИ видит, что проигрывает"
    if score > 150:
        return "перевес у ИИ"
    if score > 50:
        return "небольшой перевес у ИИ"
    if score < -150:
        return "перевес у вас"
    if score < -50:
        return "небольшой перевес у вас"
    return "позиция равная"


def notation(path: list) -> str:
    """[(c3→d4)] → «c3–d4», взятия через «:» — как пишут шашисты."""
    if not path:
        return ""
    name = lambda i: "abcdefgh"[i % 8] + str(8 - i // 8)
    sep = ":" if path[0][2] is not None else "–"
    return name(path[0][0]) + "".join(sep + name(to) for _, to, _ in path)
