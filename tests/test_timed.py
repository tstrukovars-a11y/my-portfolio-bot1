"""Посты с датой: написано сегодня, выходит само в назначенный час.

Этого не было, и цена известна — Пальмира: анонсы лежали в очереди на
подтверждение ровно те три дня, когда владелица была на турнире.
"""
from datetime import datetime

import timed

NOW = datetime(2026, 12, 10, 18, 0)


def test_a_full_date_is_not_read_as_a_time():
    """«27.11.2027 09:00» однажды прочиталось как время 27:11: точка
    разделяет и день с месяцем, и часы с минутами."""
    got = timed.parse_when("27.11.2027 09:00", NOW)
    assert (got.day, got.month, got.year, got.hour, got.minute) == \
        (27, 11, 2027, 9, 0)


def test_a_date_without_a_time_goes_out_in_the_morning():
    got = timed.parse_when("27.11.2027", NOW)
    assert (got.hour, got.minute) == (9, 0)


def test_human_wording_works():
    assert timed.parse_when("завтра 09:00", NOW) == NOW.replace(
        day=11, hour=9, minute=0)
    assert timed.parse_when("через 2 часа", NOW) == NOW.replace(hour=20)


def test_nonsense_is_refused():
    """Молча взять «сегодня в девять» за ноль часов — худшее из
    возможного: пост выйдет не тогда, и никто не узнает почему."""
    assert timed.parse_when("ерунда", NOW) is None
    assert timed.parse_when("27.11.2027 99:00", NOW) is None


def test_часы_без_пояса_иначе_база_не_принимает(monkeypatch):
    from datetime import datetime, timezone
    import digest
    import timed
    from conftest import run

    async def local():
        return datetime.now(timezone.utc)

    monkeypatch.setattr(digest, "_local_now", local)
    assert run(timed._now()).tzinfo is None
