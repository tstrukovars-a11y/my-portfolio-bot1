# sidebots.py — отдельные боты в том же процессе.
#
# Ёлка желаний и аренда машино-места — не разделы «Акцента». Человек,
# пришедший из сторис за чужим вишлистом или из домового чата за
# парковкой, не должен видеть бот новостного канала: визитку с
# теннисом, курсами и генетикой. Так уже было с кнопкой погоды, и это
# выглядело как сбой.
#
# Но и отдельный сервер на каждого — лишние деньги и лишняя база.
# Поэтому так: свой токен, свой диспетчер, свои команды — и общий
# процесс, общий порт, общая база. Telegram стучится к каждому боту на
# свой адрес /webhook/<имя>, и апдейт одного не попадает к другому.
#
# Бот без токена просто не запускается. Его отсутствие не роняет
# «Акцент»: токен вписывают в Render → Environment, когда бот создан в
# BotFather, и после перезапуска он оживает сам.
import asyncio
import hashlib
import json
import logging
import os

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import Update

# имя → переменная окружения с токеном
TOKENS = {
    "wish": "WISH_BOT_TOKEN",
    "park": "PARK_BOT_TOKEN",
}

RUNNING = {}          # имя → {"bot", "dp", "secret", "username"}

_seen = {}            # имя → множество номеров апдейтов
SEEN_LIMIT = 1000


def token_of(name: str) -> str:
    return (os.environ.get(TOKENS.get(name, ""), "") or "").strip()


def secret_of(token: str) -> str:
    """Секрет вебхука, одинаковый при каждом старте.

    Случайный секрет терял бы апдейты на каждом перезапуске: Telegram
    ещё шлёт со старым, а мы уже ждём новый.
    """
    return hashlib.sha256(f"sidebot::{token}".encode()).hexdigest()[:48]


def _router_of(name: str):
    if name == "wish":
        import wishlist
        return wishlist.router, wishlist
    if name == "park":
        import parking
        return parking.router, parking
    raise KeyError(name)


async def start(base_url: str) -> list:
    """Поднять всех ботов, у кого есть токен. Возвращает имена запущенных."""
    started = []
    for name in TOKENS:
        token = token_of(name)
        if not token:
            logging.info(f"Бот «{name}»: токена {TOKENS[name]} нет — не запускаю")
            continue
        try:
            router, module = _router_of(name)
            bot = Bot(token=token,
                      default=DefaultBotProperties(parse_mode=ParseMode.HTML))
            try:
                import fsm_storage
                dp = Dispatcher(storage=fsm_storage.PgStorage())
            except Exception:
                dp = Dispatcher()
            dp.include_router(router)

            await module.ensure_tables()
            me = await bot.get_me()
            secret = secret_of(token)
            RUNNING[name] = {"bot": bot, "dp": dp, "secret": secret,
                             "username": me.username, "token": token}
            module.attach(bot, me.username)

            if base_url:
                await bot.set_webhook(
                    url=f"{base_url}/webhook/{name}", secret_token=secret,
                    allowed_updates=dp.resolve_used_update_types(),
                    drop_pending_updates=True)
            if hasattr(module, "scheduler"):
                asyncio.create_task(module.scheduler(bot))
            started.append(name)
            logging.info(f"Бот «{name}» запущен: @{me.username}")
        except Exception as e:
            logging.exception(f"Бот «{name}» не запустился: {e}")
    return started


def _already(name: str, update_id: int) -> bool:
    seen = _seen.setdefault(name, [])
    if update_id in seen:
        return True
    seen.append(update_id)
    if len(seen) > SEEN_LIMIT:
        del seen[0]
    return False


async def _feed(name: str, update: Update):
    item = RUNNING[name]
    try:
        await item["dp"].feed_update(bot=item["bot"], update=update)
    except Exception as e:
        logging.exception(f"Бот «{name}»: ошибка в обработчике: {e}")


async def handle_webhook(path: str, headers: dict, body: bytes) -> int:
    """Код ответа для POST /webhook/<имя>."""
    name = path[len("/webhook/"):].strip("/")
    item = RUNNING.get(name)
    if not item:
        return 404
    if headers.get("x-telegram-bot-api-secret-token", "") != item["secret"]:
        logging.warning(f"Бот «{name}»: вебхук с чужим секретом отклонён")
        return 403
    try:
        update = Update.model_validate(json.loads(body.decode("utf-8")))
    except Exception as e:
        logging.warning(f"Бот «{name}»: апдейт не разобрался: {e}")
        return 200
    if not _already(name, update.update_id):
        # Отвечаем сразу, обрабатываем в фоне: медленный обработчик
        # заставил бы Telegram считать доставку неудачной и слать
        # тот же апдейт повторно.
        asyncio.create_task(_feed(name, update))
    return 200
