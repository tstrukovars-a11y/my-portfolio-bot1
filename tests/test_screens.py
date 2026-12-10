"""Экран кабинета заменяет прежний; когда нельзя — шлёт новый.

Кабинет — это переходы, и каждый шаг новым сообщением превращает
переписку в стопку меню: то, ради чего заходили, уезжает вверх.
"""
import asyncio

from aiogram.exceptions import TelegramBadRequest
import screens

class Msg:
    def __init__(self, text="старый экран", fail=None):
        self.text, self.fail = text, fail
        self.edited, self.answered = [], []
    async def edit_text(self, text, **kw):
        if self.fail:
            raise self.fail
        self.edited.append(text)
    async def answer(self, text, **kw):
        self.answered.append(text)

class Call:
    def __init__(self, message): self.message = message

def run(coro):
    return asyncio.run(coro)


def test_screen_replaces_the_previous_one():
    m = Msg()
    assert run(screens.show(Call(m), "новый")) is True
    assert m.edited == ["новый"] and not m.answered


def test_under_a_photo_a_new_message_is_sent():
    """У сообщения с картинкой текста нет — править нечего."""
    photo = Msg(text=None)
    assert run(screens.show(Call(photo), "новый")) is False
    assert photo.answered == ["новый"] and not photo.edited


def test_the_same_screen_is_not_resent():
    """Нажали ту же кнопку дважды — показывать нечего, и это не ошибка."""
    same = Msg(fail=TelegramBadRequest(method=None,
                                       message="Bad Request: message is not modified"))
    assert run(screens.show(Call(same), "новый")) is True
    assert not same.answered


def test_an_old_message_falls_back_to_a_new_one():
    """Старше двух суток Telegram править не даёт."""
    old = Msg(fail=TelegramBadRequest(method=None,
                                      message="Bad Request: message can't be edited"))
    assert run(screens.show(Call(old), "новый")) is False
    assert old.answered == ["новый"]
