"""Курсы и индексы в утреннем выпуске.

Раньше график рисовался знаками ▁▂▃ прямо в тексте, и это была
главная его беда: своего знака у текстового шрифта нет, систе́ма
подставляет чужой, и у одного читателя выходил график, у другого —
белые кирпичи вразнобой, у третьего всё переносилось на вторую строку
и читалось как второй график от своего нуля. На каждом экране по-своему.

Теперь график — картинка, одинаковая везде, а в тексте остались
только цифры. Тесты сторожат обе половины: что столбики из текста
ушли, что цифры остались, и что строки по-прежнему короткие —
перенос длинной строки портит выпуск и без графиков.
"""
import asyncio
import inspect

import fx_rates
import indices
import rates_card


# Столько знаков переживает самый крупный шрифт в пузыре телефона.
LIMIT = 26

BARS = set(fx_rates.BARS)


def run(coro):
    return asyncio.run(coro)


def _month(start: float, step: float) -> list:
    return [(f"2026-11-{d:02d}", start + d * step) for d in range(1, 31)]


def fx_block(monkeypatch) -> str:
    async def series():
        return {"EUR": _month(0.8500, 0.0005),
                "ILS": _month(3.2600, -0.0010),
                "RUB": _month(76.00, 0.09)}

    monkeypatch.setattr(fx_rates, "fetch_series", series)
    return run(fx_rates.morning_block())


def ix_block() -> str:
    rows = {"^GSPC": [6680 + i * 5 for i in range(30)],
            "^DJI": [47790 + i * 3 for i in range(30)],
            "^IXIC": [22650 + i * 9 for i in range(30)]}
    return indices.morning_block(rows)


def chart_lines(text: str) -> list:
    return [ln for ln in text.splitlines() if ln and set(ln) <= BARS]


# --- столбиков в тексте больше нет ------------------------------------

def test_в_курсах_не_осталось_текстовых_столбиков(monkeypatch):
    assert chart_lines(fx_block(monkeypatch)) == []


def test_в_индексах_не_осталось_текстовых_столбиков():
    assert chart_lines(ix_block()) == []


# --- строки по-прежнему короткие --------------------------------------

def test_строки_курсов_переживают_крупный_шрифт(monkeypatch):
    long = [ln for ln in fx_block(monkeypatch).splitlines() if len(ln) > LIMIT]
    assert not long, long


def test_строки_индексов_переживают_крупный_шрифт():
    long = [ln for ln in ix_block().splitlines() if len(ln) > LIMIT]
    assert not long, long


def test_экраны_в_боте_на_той_же_ширине():
    """Внутри бота столбики пока остались, и ширина у них одна.

    Там тот же пузырь: разойдись ширина — поломка просто переедет на
    один нажим вглубь.
    """
    for module in (fx_rates, indices):
        width = inspect.signature(module.sparkline).parameters["width"].default
        assert width == 12, f"{module.__name__}: {width}"


# --- что единицы сказаны один раз -------------------------------------

def test_единицы_курсов_названы_один_раз(monkeypatch):
    """«за сутки» и «за месяц» в каждой из трёх строк — это тридцать
    лишних знаков там, где места нет. Шапка блока говорит это за всех."""
    text = fx_block(monkeypatch)
    assert text.count("сутки") == 1, text
    assert text.count("месяц") == 1, text


def test_единицы_индексов_названы_один_раз():
    text = ix_block()
    assert text.count("сутки") == 1, text
    assert text.count("месяц") == 1, text


def test_за_доллар_сказано_хотя_бы_раз(monkeypatch):
    """Курс без «за доллар» — просто число."""
    assert "доллар" in fx_block(monkeypatch)


# --- что цифры на месте -----------------------------------------------

def test_в_курсах_остались_и_курс_и_оба_движения(monkeypatch):
    """Картинка показывает форму, а размер движения — только цифра.
    Убрав столбики, легко заодно убрать и нужное."""
    text = fx_block(monkeypatch)
    assert "Евро" in text and "Шекель" in text and "Рубль" in text
    assert "%" in text
    assert "·" in text, "движения за сутки и за месяц не разделены"
    assert any(ch in text for ch in "▲▼="), "направление пропало"


def test_рубль_с_двумя_знаками_а_евро_с_четырьмя(monkeypatch):
    """У евро суточный сдвиг — тысячные, и в двух знаках он выглядит
    нулём. У рубля четыре знака — мусор."""
    text = fx_block(monkeypatch)
    assert "Евро 0.8" in text
    assert "Рубль 78." in text


# --- картинка ---------------------------------------------------------

MONTH = [100 + i * 0.3 for i in range(30)]


def test_карточка_рисуется_и_это_png():
    data = rates_card.card(
        [("Евро", 0.9212, 0.23, 2.5, [0.9 + i * 0.0008 for i in range(30)])],
        [("S&P 500", 7047, -2.91, -7.5, MONTH[::-1])])
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(data) > 5000, "картинка подозрительно пустая"


def test_шрифт_с_кириллицей_лежит_в_репозитории():
    """На Render системных шрифтов может не быть, и подписи вышли бы
    квадратиками — молча, без единой ошибки в логе."""
    assert (rates_card.FONT_DIR / "DejaVuSans.ttf").exists()
    assert (rates_card.FONT_DIR / "DejaVuSans-Bold.ttf").exists()


def test_карточка_без_данных_ничего_не_рисует():
    """Пустая карточка в канале хуже отсутствующей."""
    assert rates_card.card([], []) == b""


def test_рубли_и_индексы_пишутся_по_разному():
    """0.9212 — это курс, 7 047 — это индекс. Одним правилом не выйдет."""
    assert rates_card._money(0.9212) == "0.9212"
    assert rates_card._money(82.77) == "82.77"
    assert rates_card._money(7047) == "7 047"


def test_направление_красит_строку():
    assert rates_card._tone(2.5) == rates_card.UP
    assert rates_card._tone(-2.5) == rates_card.DOWN
    assert rates_card._tone(0.0) == rates_card.FLAT
