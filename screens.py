# screens.py — экран кабинета заменяет предыдущий, а не ложится под него.
#
# Кабинет — это переходы: меню, раздел, карточка, назад. Если каждый
# шаг присылать новым сообщением, через минуту вся переписка состоит из
# меню, а то, ради чего заходили, уезжает вверх. Человек перестаёт
# понимать, где он находится, и листает ленту вместо того, чтобы читать
# экран.
#
# Поэтому шаг правит текущее сообщение. Это не всегда возможно, и тогда
# мы молча отправляем новое — лучше лишнее сообщение, чем экран, который
# не открылся:
#   • под фотографией или другим вложением текст не правится вовсе;
#   • сообщение старше двух суток Telegram править не даёт;
#   • текст и клавиатура те же — Telegram отвечает «not modified», и это
#     не ошибка, а «показывать нечего».
import logging

from aiogram.exceptions import TelegramBadRequest


async def show(call, text: str, reply_markup=None, **kwargs):
    """Показать экран на месте предыдущего.

    Возвращает True, если удалось заменить, и False, если пришлось
    отправить новое сообщение, — вызывающему это обычно безразлично, но
    в тестах по нему видно, какой путь сработал.
    """
    message = getattr(call, "message", None)
    if message is None:
        return False

    # У сообщения с картинкой нет текста, и edit_text на нём падает.
    # Проверяем заранее, чтобы не ловить исключение там, где всё ясно.
    if getattr(message, "text", None) is not None:
        try:
            await message.edit_text(text, reply_markup=reply_markup, **kwargs)
            return True
        except TelegramBadRequest as e:
            if "not modified" in str(e).lower():
                # Тот же экран: человек нажал ту же кнопку дважды.
                return True
            logging.info(f"Экран не заменился, шлю новый: {e}")
        except Exception as e:
            logging.info(f"Экран не заменился, шлю новый: {e}")

    await message.answer(text, reply_markup=reply_markup, **kwargs)
    return False
