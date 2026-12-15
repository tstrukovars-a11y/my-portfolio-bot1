"""Канал новостей: кнопки-ссылки, своя кнопка, ссылка на пост."""
import inspect

import news_channel as nc


def test_своя_кнопка_разбирается():
    assert nc.parse_custom("🏆 Турниры — https://example.org/rating") == \
        ("🏆 Турниры", "https://example.org/rating")
    assert nc.parse_custom("Турниры | https://x.org") == ("Турниры", "https://x.org")
    assert nc.parse_custom("просто текст") is None
    assert nc.parse_custom("Турниры — example.org") is None, "без https не ссылка"


def test_под_постом_только_ссылки():
    """Правило 1: нажатие в канале ничего не печатает в канал. Ссылка
    уводит в личку, а обработчика нажатия, который мог бы ответить в
    канал, у этих кнопок нет вовсе."""
    kb = nc.post_keyboard(["weather", "akcent"], "AkcentBot", "https://t.me/akcent",
                          [("🏆 Турниры", "https://x.org")])
    buttons = [b for row in kb.inline_keyboard for b in row]
    assert [b.url for b in buttons] == [
        "https://t.me/AkcentBot?start=weather", "https://t.me/akcent", "https://x.org"]
    assert all(b.callback_data is None for b in buttons)


def test_без_адреса_акцента_кнопка_не_ставится():
    assert nc.post_keyboard(["akcent"], "AkcentBot", "", []) is None


def test_ссылка_на_пост():
    assert nc.post_link(-1001234, "news", 7) == "https://t.me/news/7"
    assert nc.post_link(-1001234, "", 7) == "https://t.me/c/1234/7"


def test_всё_только_для_владелицы_и_только_в_личке():
    src = inspect.getsource(nc)
    for name in ("start", "toggle", "ask_custom", "drop_custom", "preview",
                 "cancel", "publish"):
        assert "_owner(" in inspect.getsource(getattr(nc, name)), name
    assert 'F.chat.type == "private"' in inspect.getsource(nc.start) or \
        'F.chat.type == "private"' in src


def test_подключено_к_боту():
    import main
    assert "news_channel.router" in inspect.getsource(main)
