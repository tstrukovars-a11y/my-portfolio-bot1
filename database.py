import json
import os
import logging
import secrets
from datetime import datetime, timedelta, timezone

import asyncpg

# Render даёт строку вида postgres://..., приводим к схеме postgresql:// для совместимости
# Пробелы и перевод строки в переменной окружения — обычное дело при
# копировании адреса мышью, а asyncpg от них спотыкается молча.
DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)


def _ssl_context():
    """Шифрование без проверки сертификата — то же, что делает sslmode=require.

    Облачные базы (Render, Neon, Supabase) подписывают сертификаты своим
    центром, и строгая проверка рвёт соединение там, где сама база считает
    его нормальным. Шифрование при этом остаётся: перехватить переписку с
    базой нельзя, не проверяется только то, чей именно сертификат.
    """
    import ssl
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


def _dsn_candidates() -> list:
    """[(адрес, как называть, ssl)] в порядке проверки.

    Внешний адрес базы (External Database URL у Render, Neon и прочие
    облака) принимает только шифрованное соединение, а asyncpg сам его не
    включает и падает с «SSL/TLS required». Внутренний адрес Render,
    наоборот, шифрование может не предлагать вовсе.

    Раньше мы управляли этим через sslmode в самой строке подключения, и
    это подвело: строку разбирают по-разному, а при sslmode=disable в
    адресе запасного варианта не оставалось совсем. Теперь шифрование
    задаётся параметром ssl — asyncpg понимает его однозначно.
    """
    if not DATABASE_URL:
        return []

    # sslmode из адреса вырезаем: шифрованием управляем параметром ssl, а
    # два источника правды спорили бы между собой. Заодно это чинит случай,
    # когда в адресе стоит sslmode=disable, а база требует шифрование.
    import re as _re
    bare = _re.sub(r"[?&]sslmode=[^&]*", "", DATABASE_URL)

    # Сначала шифрованное соединение, потом открытое. Именно в таком
    # порядке: облачная база чаще требует SSL, чем не умеет его вовсе,
    # а «SSL/TLS required» получается как раз при попытке без него.
    return [(bare, "шифрованное", _ssl_context()),
            (bare, "открытое", None)]

_pool = None

# Каким способом удалось подключиться — видно в /tennis_alerts, чтобы не
# гадать, шифруется ли соединение.
POOL_MODE = {"how": "ещё не подключались", "attempts": []}

# Пул собирает только один вызов за раз. Без замка десяток обработчиков,
# столкнувшихся на упавшей базе, начинают собирать по своему пулу каждый:
# отчёты о попытках перетирают друг друга, а база получает залп
# подключений ровно тогда, когда ей и так плохо.
_pool_lock = None


def _lock():
    global _pool_lock
    if _pool_lock is None:
        import asyncio as _asyncio
        _pool_lock = _asyncio.Lock()
    return _pool_lock

# Язык пользователя дублируется в памяти процесса. Это страховка: если база
# недоступна (истёк бесплатный Postgres на Render, не резолвится хост,
# сменился DATABASE_URL), навигация по боту обязана продолжать работать —
# раньше любая ошибка БД убивала хендлер, и кнопки просто «не нажимались».
_lang_cache: dict[int, str] = {}

# Отдельная "схема" (namespace) внутри общей базы — изолирует таблицы этого бота
# от таблиц других ботов, использующих ту же самую бесплатную базу Postgres на Render.
# Указывается явно в каждом запросе (а не через SET search_path), потому что
# бесплатный Postgres на Render обычно работает через PgBouncer в режиме
# transaction pooling, где session-level настройки вроде search_path могут
# не сохраняться между запросами.
SCHEMA = "vizitka_bot"


# Общая схема для учёта: сюда пишут ВСЕ боты, а не только этот. Собственные
# таблицы каждого бота лежат в своей схеме, финансы — в одной на всех, иначе
# сводный отчёт пришлось бы собирать запросами по чужим неймспейсам.
FINANCE_SCHEMA = "finance"


# Последняя ошибка базы — в памяти процесса, а не в самой базе: когда
# падает база, записать причину в неё невозможно, а именно тогда она и
# нужна. Владелец видит её командой, не залезая в логи Render.
LAST_ERROR = {"when": None, "what": ""}


def note_error(where: str, error: Exception):
    from datetime import datetime as _dt, timezone as _tz
    LAST_ERROR["when"] = _dt.now(_tz.utc)
    LAST_ERROR["what"] = f"{where}: {type(error).__name__}: {str(error)[:200]}"


async def health() -> dict:
    """Жива ли база и есть ли нужные таблицы — для разбора поломок"""
    out = {"ok": False, "error": "", "now": None, "tables": {}}

    async def look():
        pool = await get_pool()
        async with pool.acquire() as conn:
            out["now"] = await conn.fetchval("SELECT NOW()")
            for name in ("match_alerts", "match_picks", "settings"):
                # Приведение к text обязательно: без него asyncpg не может
                # определить тип параметра и падает на самой проверке.
                out["tables"][name] = await conn.fetchval(
                    "SELECT to_regclass($1::text) IS NOT NULL", f"{SCHEMA}.{name}")
        return True

    try:
        # Через тот же повтор, что и записи: команда проверки заодно чинит
        # зависший пул, а не просто сообщает, что он завис.
        await retry_write("обзор базы", look)
        out["ok"] = True
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {str(e)[:200]}"
        out["attempts"] = list(POOL_MODE.get("attempts") or [])
        out["target"] = describe_db_target()
        out["driver"] = getattr(asyncpg, "__version__", "?")
        note_error("health", e)
    return out


async def _init_connection(conn):
    """Выполняется при каждом новом соединении: гарантирует существование схемы"""
    await conn.execute(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}")
    await conn.execute(f"CREATE SCHEMA IF NOT EXISTS {FINANCE_SCHEMA}")


def describe_db_target() -> str:
    """Хост и имя базы из DATABASE_URL без пароля — чтобы безопасно писать в логи"""
    if not DATABASE_URL:
        return "DATABASE_URL не задан"
    try:
        from urllib.parse import urlparse
        parsed = urlparse(DATABASE_URL)
        return f"{parsed.hostname}:{parsed.port or 5432}{parsed.path}"
    except Exception:
        return "не удалось разобрать DATABASE_URL"


_pool_failure_logged = False


async def get_pool():
    """Возвращает пул соединений, создаёт при первом обращении"""
    if _pool is not None:
        return _pool
    async with _lock():
        # Пока ждали замок, пул мог собрать кто-то другой.
        if _pool is not None:
            return _pool
        return await _build_pool()


async def _build_pool():
    global _pool, _pool_failure_logged

    candidates = _dsn_candidates()
    if not candidates:
        raise RuntimeError("DATABASE_URL не задан")

    # Ошибки собираем в свой список и выкладываем целиком в конце. Раньше
    # список пополнялся на ходу, и соседний вызов, начав свою попытку,
    # затирал его на середине — в отчёт попадала половина правды.
    attempts = []
    last_error = None
    for dsn, ssl_note, ssl_mode in candidates:
        try:
            # Бесплатный Postgres на Render даёт мало соединений сразу
            # всем, кто в него ходит, а база у ботов общая. Держим малый
            # пул и отпускаем простаивающие: лишние соединения тут не
            # ускоряют, а отнимают.
            _pool = await asyncpg.create_pool(
                dsn, min_size=1, max_size=3, init=_init_connection,
                ssl=ssl_mode, command_timeout=30,
                max_inactive_connection_lifetime=300,
            )
            # Создание пула само по себе ничего не доказывает: соединения
            # открываются по мере надобности, и отказ вылезает потом —
            # посреди работы, когда запасного варианта уже не пробуют.
            async with _pool.acquire() as probe:
                await probe.fetchval("SELECT 1")
            _pool_failure_logged = False
            POOL_MODE["how"] = ssl_note
            POOL_MODE["attempts"] = attempts
            # Старая ошибка после удачного подключения только путает: она
            # висела в отчёте как свежая, хотя относилась ко времени, когда
            # база лежала.
            LAST_ERROR["when"], LAST_ERROR["what"] = None, ""
            logging.info(f"Подключение к базе установлено ({ssl_note}): {describe_db_target()}")
            return _pool
        except Exception as e:
            last_error = e
            attempts.append((ssl_note, f"{type(e).__name__}: {str(e)[:160]}"))
            logging.warning(f"Подключение {ssl_note} не удалось: {e}")
            # Неудачный пул надо закрыть: иначе он останется висеть с
            # мёртвыми соединениями, а следующий кандидат создаст ещё один.
            if _pool is not None:
                try:
                    await _pool.close()
                except Exception:
                    pass
                _pool = None

    POOL_MODE["attempts"] = attempts

    # Адрес пишем только при первом сбое: иначе каждая кнопка засыпает логи
    # одной и той же строкой, а найти причину всё равно нельзя.
    if not _pool_failure_logged:
        logging.error(
            f"Не удалось подключиться к базе ни с SSL, ни без него. "
            f"Адрес из DATABASE_URL: {describe_db_target()}"
        )
        _pool_failure_logged = True
    raise last_error


CONNECTION_WORDS = ("ssl", "connection", "closed", "terminated", "timeout",
                    "authorization", "too many clients")


def is_connection_error(error: Exception) -> bool:
    """Похоже ли на обрыв связи, а не на ошибку в запросе.

    Запрос с опечаткой повторять бессмысленно, а оборванное соединение —
    ровно то, что чинится второй попыткой.
    """
    return any(word in f"{type(error).__name__} {error}".lower()
               for word in CONNECTION_WORDS)


async def reset_pool():
    """Забыть пул: следующий вызов соберёт его заново и переберёт адреса"""
    global _pool
    old, _pool = _pool, None
    if old is not None:
        try:
            await old.close()
        except Exception:
            pass


async def retry_write(where: str, action):
    """Выполнить запись, а при обрыве связи — пересобрать пул и повторить.

    База на Render может сменить требования к SSL или просто перезапуститься:
    старые соединения тогда живы, а новые не открываются, и запись падает,
    хотя чтение работает. Одна повторная попытка это закрывает.
    """
    try:
        return await action()
    except Exception as e:
        if not is_connection_error(e):
            raise
        logging.warning(f"{where}: связь с базой оборвалась ({e}). Пересобираю пул.")
        note_error(f"{where} — пересобрала пул", e)
        await reset_pool()
        return await action()


async def measure_latency() -> float:
    """Время простейшего запроса к базе, в миллисекундах.

    Один этот замер отвечает на вопрос «тормозит сеть или код»: внутренний адрес
    Render в том же регионе даёт единицы миллисекунд, внешний — сотни, и тогда
    каждое обращение к базе видно на глаз.
    """
    import time
    pool = await get_pool()
    started = time.perf_counter()
    async with pool.acquire() as conn:
        await conn.fetchval("SELECT 1")
    return (time.perf_counter() - started) * 1000


async def init_db():
    """Инициализация базы данных и создание всех необходимых таблиц"""
    pool = await get_pool()

    try:
        latency = await measure_latency()
        verdict = ("внутренний адрес, быстро" if latency < 20 else
                   "терпимо" if latency < 80 else
                   "МЕДЛЕННО — похоже на внешний адрес базы, отклик бота будет вязким")
        logging.info(f"Задержка до базы: {latency:.0f} мс ({verdict})")
    except Exception as e:
        logging.warning(f"Не удалось измерить задержку до базы: {e}")

    async with pool.acquire() as conn:
        # Одноразовая очистка "недоделанных" таблиц от прошлых прерванных попыток
        # деплоя. Срабатывает только один раз благодаря маркеру _schema_version —
        # при всех следующих запусках эта проверка пропускается, и данные между
        # деплоями сохраняются как положено.
        marker_exists = await conn.fetchval(
            "SELECT EXISTS (SELECT FROM information_schema.tables "
            f"WHERE table_schema = '{SCHEMA}' AND table_name = '_schema_version')"
        )
        if not marker_exists:
            for table_name in [
                "quizzes", "user_answers", "subscriptions", "recipes", "books",
                "payments", "ai_limits", "users", "user_logs", "daily_news", "game_partners"
            ]:
                await conn.execute(f"DROP TABLE IF EXISTS {SCHEMA}.{table_name} CASCADE")
            await conn.execute(f"CREATE TABLE {SCHEMA}._schema_version (version INTEGER)")
            await conn.execute(f"INSERT INTO {SCHEMA}._schema_version (version) VALUES (1)")
            logging.info("Выполнена одноразовая очистка испорченных таблиц")

        # 1. Таблицы для квизов
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.quizzes (
            poll_id TEXT PRIMARY KEY,
            message_id BIGINT,
            question TEXT,
            correct_option_id INTEGER
        )""")
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.user_answers (
            user_id BIGINT,
            poll_id TEXT,
            is_correct INTEGER,
            PRIMARY KEY (user_id, poll_id)
        )""")

        # 2. Таблица для подписок
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.subscriptions (
            user_id BIGINT PRIMARY KEY,
            expires_at TEXT
        )""")

        # Напоминания о матчах. Отметка в общем канале — личная: кто на что
        # подписался, видит только бот, а ссылка уходит в личку к началу.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.match_alerts (
            user_id BIGINT NOT NULL,
            match_id TEXT NOT NULL,
            tour TEXT NOT NULL,
            title TEXT,
            starts_at TIMESTAMP,
            sent BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (user_id, match_id)
        )""")

        # Выставочные матчи, вписанные владелицей: в источнике туров их
        # нет. starts_at — UTC без пояса, как у напоминаний.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.show_matches (
            id SERIAL PRIMARY KEY,
            players TEXT NOT NULL,
            event TEXT NOT NULL DEFAULT '',
            starts_at TIMESTAMP NOT NULL,
            watch TEXT NOT NULL DEFAULT '',
            posted BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")

        # Третье уведомление — итог матча. Колонка отдельная от sent:
        # напоминание о начале и сообщение о конце — разные события, и
        # одно не должно гасить другое.
        await conn.execute(
            f"ALTER TABLE {SCHEMA}.match_alerts "
            f"ADD COLUMN IF NOT EXISTS result_sent BOOLEAN NOT NULL DEFAULT FALSE")

        # =============================================================
        # РОЗЫГРЫШИ НА МЕРОПРИЯТИИ
        # =============================================================
        #
        # «Северная Пальмира» — день с несколькими матчами. Зритель
        # заходит по QR, на каждом матче отвечает на один вопрос, окно
        # ответа закрывается само, а вечером трое первых получают призы.
        #
        # Почему своё окно у каждого опроса, а не «до начала матча».
        # Здесь голосуют, УЖЕ ГЛЯДЯ на корт: вопрос открывается с первым
        # мячом и закрывается через четверть часа. Общего правила
        # «прогноз только до матча» тут не хватает — оно про другой
        # конкурс, ежедневный, в канале.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.draw_events (
            id SERIAL PRIMARY KEY,
            slug TEXT UNIQUE NOT NULL,
            title TEXT NOT NULL,
            event_date DATE,
            prizes SMALLINT NOT NULL DEFAULT 3,
            rules TEXT,
            status TEXT NOT NULL DEFAULT 'open',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")

        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.draw_polls (
            id SERIAL PRIMARY KEY,
            event_id INTEGER NOT NULL,
            match_id TEXT,
            question TEXT NOT NULL,
            option_a TEXT NOT NULL,
            option_b TEXT NOT NULL,
            opens_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            closes_at TIMESTAMP NOT NULL,
            correct SMALLINT,
            closed BOOLEAN NOT NULL DEFAULT FALSE
        )""")

        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.draw_answers (
            poll_id INTEGER NOT NULL,
            user_id BIGINT NOT NULL,
            side SMALLINT NOT NULL,
            answered_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (poll_id, user_id)
        )""")

        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.draw_members (
            event_id INTEGER NOT NULL,
            user_id BIGINT NOT NULL,
            joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (event_id, user_id)
        )""")

        # Призы за места: фотография и подпись. Фото — file_id Telegram,
        # а не файл на диске: диск на Render не переживает деплой, а
        # file_id живёт у Telegram и ничего не весит.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.draw_prizes (
            event_id INTEGER NOT NULL,
            place SMALLINT NOT NULL,
            photo_file_id TEXT,
            caption TEXT,
            PRIMARY KEY (event_id, place)
        )""")

        # Где и когда вручают. Фотография места нужна не для красоты: на
        # большой площадке «подойдите к организатору» не находят, а
        # снимок стойки находят сразу.
        for statement in (
            f"ALTER TABLE {SCHEMA}.draw_events ADD COLUMN IF NOT EXISTS meet_at TIMESTAMP",
            f"ALTER TABLE {SCHEMA}.draw_events ADD COLUMN IF NOT EXISTS meet_place TEXT",
            f"ALTER TABLE {SCHEMA}.draw_events ADD COLUMN IF NOT EXISTS meet_photo TEXT",
            f"ALTER TABLE {SCHEMA}.draw_events ADD COLUMN IF NOT EXISTS final_photo TEXT",
        ):
            await conn.execute(statement)

        # Опрос ещё не разослан / уже разослан. Расписание заводится
        # заранее, а вопрос уходит в минуту начала матча — без отметки
        # планировщик рассылал бы его каждый свой проход.
        await conn.execute(
            f"ALTER TABLE {SCHEMA}.draw_polls "
            f"ADD COLUMN IF NOT EXISTS sent BOOLEAN NOT NULL DEFAULT FALSE")

        # Итоговые места. Записываются, когда сетка доиграна: сама сетка
        # потом очистится или перезапустится, а список призёров нужен и
        # для рассылки, и для переписки, и для отчёта.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.draw_winners (
            event_id INTEGER NOT NULL,
            place SMALLINT NOT NULL,
            user_id BIGINT NOT NULL,
            name TEXT,
            notified BOOLEAN NOT NULL DEFAULT FALSE,
            PRIMARY KEY (event_id, place)
        )""")

        # Свой канал у конкурса. Нужен ради тестового прогона: настройка
        # digest_chat одна на весь бот, и менять её ради репетиции
        # опасно — забыли вернуть, и утренний выпуск ушёл в закрытый
        # канал. Здесь же тестовый конкурс живёт в своём месте, а
        # «Акцент» не трогается вовсе. Пусто — значит канал дайджеста.
        await conn.execute(
            f"ALTER TABLE {SCHEMA}.draw_events "
            f"ADD COLUMN IF NOT EXISTS channel_id BIGINT")

        # Переписка с победителем. Не общая поддержка, а разговор внутри
        # конкретного конкурса: «куда подойти», «я уже тут», «спасибо».
        # Храним, чтобы владелица видела нить, а не отдельные выкрики.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.draw_chat (
            id SERIAL PRIMARY KEY,
            event_id INTEGER NOT NULL,
            user_id BIGINT NOT NULL,
            from_owner BOOLEAN NOT NULL DEFAULT FALSE,
            text TEXT,
            photo_file_id TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")

        # Журнал попыток игры. Таблица рекордов хранит ЛУЧШИЙ результат
        # за всё время, а кругу сетки нужен результат именно его десяти
        # минут: иначе участник с давним рекордом проходил бы круги, не
        # притронувшись к телефону.
        #
        # Сама игра об этом не знает и не должна: она просто пишет
        # попытку, а круг потом берёт максимум за своё окно.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.rally_attempts (
            id SERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL,
            score INTEGER NOT NULL,
            made_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")
        await conn.execute(
            f"CREATE INDEX IF NOT EXISTS rally_attempts_user_time "
            f"ON {SCHEMA}.rally_attempts (user_id, made_at)")

        # Сетка розыгрыша. На круг отводится время — без него один
        # неявившийся останавливает весь вечер.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.draw_brackets (
            id SERIAL PRIMARY KEY,
            event_id INTEGER NOT NULL,
            size SMALLINT NOT NULL,
            round_no SMALLINT NOT NULL DEFAULT 1,
            round_opened_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            round_closes_at TIMESTAMP NOT NULL,
            status TEXT NOT NULL DEFAULT 'running',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")

        # Номер сета внутри круга. Круг играется до двух выигранных
        # сетов: человек, который отыграл, не должен гадать, прошёл он
        # или нет. «Сравним числа в конце» этого не даёт — счёт соперника
        # ему неизвестен.
        await conn.execute(
            f"ALTER TABLE {SCHEMA}.draw_brackets "
            f"ADD COLUMN IF NOT EXISTS set_no SMALLINT NOT NULL DEFAULT 1")

        # Результат каждого сета — отдельно. Без него после второго сета
        # не сказать, кто ведёт: журнал попыток знает только время, а не
        # то, к какому сету попытка относилась.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.draw_bracket_sets (
            bracket_id INTEGER NOT NULL,
            round_no SMALLINT NOT NULL,
            set_no SMALLINT NOT NULL,
            user_id BIGINT NOT NULL,
            score INTEGER,
            won BOOLEAN NOT NULL DEFAULT FALSE,
            PRIMARY KEY (bracket_id, round_no, set_no, user_id)
        )""")

        # Места сетки по кругам. user_id = NULL — пропуск круга либо
        # место, которое ещё не определилось.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.draw_bracket_slots (
            bracket_id INTEGER NOT NULL,
            round_no SMALLINT NOT NULL,
            slot SMALLINT NOT NULL,
            user_id BIGINT,
            seed SMALLINT,
            PRIMARY KEY (bracket_id, round_no, slot)
        )""")

        # Пара игроков у заполненной вручную статистики. Нужна, чтобы
        # не просить одно и то же дважды: матчи разные, а пара та же.
        await conn.execute(
            f"ALTER TABLE {SCHEMA}.match_h2h "
            f"ADD COLUMN IF NOT EXISTS pair_key TEXT")

        # История личных встреч — та, что принадлежит нам.
        #
        # У источника её нет: он отдаёт сегодняшнее табло и забывает о
        # нём через день. Поэтому каждый завершённый матч записываем
        # сами — парой игроков, а не строкой «Шелтон — Шубладзе».
        # Строка не даёт спросить «все матчи этой пары», а пара даёт.
        #
        # Имена хранятся в нижнем регистре и отсортированными: пара
        # «Сорана — Крыстя» и «Крыстя — Сорана» должна быть одной.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.h2h_matches (
            match_id TEXT PRIMARY KEY,
            player_a TEXT NOT NULL,
            player_b TEXT NOT NULL,
            winner TEXT,
            score TEXT,
            tournament TEXT,
            surface TEXT,
            tour TEXT,
            played_on DATE,
            recorded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
        await conn.execute(
            f"CREATE INDEX IF NOT EXISTS h2h_matches_pair "
            f"ON {SCHEMA}.h2h_matches (player_a, player_b)")

        # Покрытие турнира — поправки владелицы поверх справочника.
        # Справочник (surfaces.py) знает крупные турниры и не меняется;
        # сюда попадает то, чего в нём нет, и то, где он ошибся.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.tournament_surface (
            name TEXT PRIMARY KEY,
            tour TEXT,
            surface TEXT NOT NULL,
            set_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")

        # Пометка «показательный» живёт рядом с покрытием: это знание
        # о том же турнире. Покрытие при этом становится необязательным
        # — у показательного его можно не указывать вовсе.
        for statement in (
            f"ALTER TABLE {SCHEMA}.tournament_surface "
            f"ADD COLUMN IF NOT EXISTS exhibition BOOLEAN NOT NULL DEFAULT FALSE",
            f"ALTER TABLE {SCHEMA}.tournament_surface "
            f"ALTER COLUMN surface DROP NOT NULL",
        ):
            try:
                await conn.execute(statement)
            except Exception as e:
                logging.warning(f"Миграция покрытий: {e}")

        # Турниры, покрытие которых неизвестно. Копятся сами, когда бот
        # встречает их в результатах: спросить у владелицы можно только
        # то, о чём знаешь, что не знаешь.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.surface_unknown (
            name TEXT PRIMARY KEY,
            tour TEXT,
            seen_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")

        # Факты о матче, которые нельзя восстановить задним числом.
        #
        # Живая табличка источника держит только свежие матчи: через
        # день-два матч из неё пропадает, и «кто там выиграл» узнать уже
        # неоткуда. Для конкурса прогнозов это смертельно — серию не из
        # чего считать. Поэтому исход записывается в ту минуту, когда
        # его видно.
        #
        # Время начала здесь же: по нему видно, поставлен прогноз ДО
        # матча или после. Известно оно уже при публикации расписания.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.match_facts (
            match_id TEXT PRIMARY KEY,
            tour TEXT,
            title TEXT,
            starts_at TIMESTAMP,
            winner_side SMALLINT,
            decided_at TIMESTAMP
        )""")

        # Прогноз, поставленный после начала матча, прогнозом не является.
        # Запрещать его не стали: в канале по старым постам голосуют, и
        # это задумано. Вместо запрета — отметка, по которой конкурс
        # такие голоса просто не считает.
        await conn.execute(
            f"ALTER TABLE {SCHEMA}.match_picks "
            f"ADD COLUMN IF NOT EXISTS before_start BOOLEAN NOT NULL DEFAULT TRUE")

        # Номер личной карточки матча. Нужен, чтобы при чужом голосе
        # обновить доли у ВСЕХ подписчиков этого матча, а не только у
        # того, кто нажал: без этого «разброс растёт на глазах» виден
        # одному человеку, а остальные смотрят на старые проценты.
        await conn.execute(
            f"ALTER TABLE {SCHEMA}.match_alerts "
            f"ADD COLUMN IF NOT EXISTS card_message_id BIGINT")

        # Прогнозы на матч. Кнопка в канале одна на всех, а мнение у
        # каждого своё: храним выбор по человеку, показываем — долю.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.match_picks (
            user_id BIGINT NOT NULL,
            match_id TEXT NOT NULL,
            side SMALLINT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (user_id, match_id)
        )""")

        # Личные встречи перед матчем. Заполняет владелица вручную: у
        # источника табло их нет, а придумывать историю встреч нельзя —
        # это ровно то выдуманное число, которого мы избегаем везде.
        #
        # Поля отдельными колонками, а не одним текстом: так пост
        # собирается одинаково у всех матчей, и видно, чего не хватает.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.match_h2h (
            match_id TEXT PRIMARY KEY,
            tour TEXT,
            title TEXT,
            meetings SMALLINT,
            wins_first SMALLINT,
            surfaces TEXT,
            years TEXT,
            note TEXT,
            published BOOLEAN NOT NULL DEFAULT FALSE,
            filled_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")

        # 3. Таблицы для контента (рецепты и книги)
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.recipes (
            id SERIAL PRIMARY KEY,
            category TEXT,
            title TEXT,
            text_content TEXT,
            video_file_id TEXT,
            link_url TEXT
        )""")
        # Фото добавлено позже: у таблиц, созданных раньше, колонки нет,
        # а CREATE TABLE IF NOT EXISTS её не дорисует.
        await conn.execute(
            f"ALTER TABLE {SCHEMA}.recipes ADD COLUMN IF NOT EXISTS photo_file_id TEXT"
        )
        # Один и тот же пост не должен попасть в банк дважды — ни из канала,
        # ни при импорте пересылкой.
        await conn.execute(
            f"ALTER TABLE {SCHEMA}.recipes ADD COLUMN IF NOT EXISTS source_key TEXT"
        )
        # Индекс обязан быть ОБЫЧНЫМ, а не частичным. Postgres не выводит
        # частичный индекс из «ON CONFLICT (source_key)» — предикат пришлось бы
        # дословно повторять в каждом запросе, иначе он падает с «no unique or
        # exclusion constraint matching the ON CONFLICT specification».
        # Отдельный WHERE тут и не нужен: NULL-значения уникальный индекс
        # считает различными, так что старые записи без source_key не мешают.
        await conn.execute(
            f"DROP INDEX IF EXISTS {SCHEMA}.recipes_source_key_idx"
        )
        await conn.execute(
            f"CREATE UNIQUE INDEX IF NOT EXISTS recipes_source_key_uniq "
            f"ON {SCHEMA}.recipes (source_key)"
        )
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.books (
            id SERIAL PRIMARY KEY,
            category TEXT,
            text_content TEXT,
            cover_file_id TEXT
        )""")

        # Номер поста книги в её канале — чтобы правка не плодила копии,
        # как это уже устроено у путешествий.
        await conn.execute(
            f"ALTER TABLE {SCHEMA}.books ADD COLUMN IF NOT EXISTS channel_msg_id BIGINT")

        # Партнёрская ссылка у каждой книги своя: магазины дают ссылку на
        # страницу товара, а не шаблон с подстановкой названия.
        await conn.execute(
            f"ALTER TABLE {SCHEMA}.books ADD COLUMN IF NOT EXISTS buy_url TEXT")

        # Вторая ссылка — второй магазин. Бумага и файл это разный товар, и
        # читателю нужен выбор; одной ячейкой он превращался в «или-или».
        await conn.execute(
            f"ALTER TABLE {SCHEMA}.books ADD COLUMN IF NOT EXISTS buy_url2 TEXT")

        # 4. Таблица для логов платежей
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.payments (
            invoice_id TEXT PRIMARY KEY,
            user_id BIGINT,
            amount REAL,
            currency TEXT,
            status TEXT,
            created_at TEXT
        )""")

        # 5. Таблица для лимитов ИИ
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.ai_limits (
            user_id BIGINT PRIMARY KEY,
            requests_count INTEGER DEFAULT 0,
            last_request_date TEXT
        )""")

        # 6. Таблица языка пользователя
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.users (
            user_id BIGINT PRIMARY KEY,
            lang TEXT
        )""")

        # 7. Продуктовые логи для DAU/MAU и долей трафика
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.user_logs (
            id SERIAL PRIMARY KEY,
            user_id BIGINT,
            section TEXT,
            lang TEXT,
            timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")

        # 8. Ежедневные новости по странам
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.daily_news (
            country TEXT PRIMARY KEY,
            content TEXT,
            fetched_at TEXT
        )""")

        # 9. Головоломки: банк задач, импортированных из quiz-опросов канала
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.puzzles (
            id SERIAL PRIMARY KEY,
            source_poll_id TEXT UNIQUE,
            question TEXT NOT NULL,
            options TEXT NOT NULL,
            correct_option_id INTEGER NOT NULL,
            explanation TEXT,
            added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")

        # 10. Завершённые прохождения (для итогового балла и статистики)
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.puzzle_rounds (
            id SERIAL PRIMARY KEY,
            user_id BIGINT,
            total INTEGER,
            correct INTEGER,
            finished_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")

        # 11. Каждый отдельный ответ — нужен для точности по конкретным задачам
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.puzzle_answers (
            id SERIAL PRIMARY KEY,
            user_id BIGINT,
            puzzle_id INTEGER,
            is_correct BOOLEAN,
            answered_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")

        # 11а. Какая задача когда выходила в канал: по ней считается
        # статистика дня и отбираются ещё не публиковавшиеся.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.puzzle_posts (
            id SERIAL PRIMARY KEY,
            puzzle_id INTEGER,
            chat_id BIGINT,
            message_id BIGINT,
            published_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
        # Раньше хранили только «верно/неверно». Чтобы показать счётчик на
        # кнопке, нужен сам выбор.
        await conn.execute(
            f"ALTER TABLE {SCHEMA}.puzzle_answers "
            "ADD COLUMN IF NOT EXISTS choice INTEGER")

        # 11б. Рейтинг тура: кого показывать в анонсе. Тянется у ESPN раз в
        # неделю, чтобы список сильнейших не устаревал в коде.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.tennis_ranking (
            tour TEXT NOT NULL,
            place INTEGER NOT NULL,
            name TEXT NOT NULL,
            country TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (tour, place)
        )""")

        # Свои написания имён: словарь в коде покрывает не всех, а
        # исправлять написание не должно требовать деплоя.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.player_names (
            name_en TEXT PRIMARY KEY,
            name_ru TEXT NOT NULL,
            added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")

        # 11в. Картины: собственная галерея-магазин.
        # Цена хранится числом и может быть пустой — «по запросу» это
        # нормальная позиция для живописи, а не отсутствие данных.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.artworks (
            id SERIAL PRIMARY KEY,
            title TEXT NOT NULL,
            year INTEGER,
            technique TEXT,
            size TEXT,
            price BIGINT,
            story TEXT,
            photo_file_id TEXT,
            status TEXT NOT NULL DEFAULT 'available',
            ordering INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")

        # Номер поста работы в канале — чтобы правка не плодила копии.
        await conn.execute(
            f"ALTER TABLE {SCHEMA}.artworks "
            "ADD COLUMN IF NOT EXISTS channel_msg_id BIGINT")

        # За сколько работа ушла на самом деле — отдельно от того,
        # сколько за неё просят.
        #
        # Это разные числа, и смешивать их нельзя. «Прошу» — намерение,
        # оно меняется и бывает неверным. «Продано за» — факт, он не
        # меняется никогда и в нём весь смысл: по реализованным ценам
        # считается, сколько стоит следующая работа, и из них же
        # вырастает довод для покупателя. Одно поле на оба превращает
        # будущую статистику в список догадок.
        await conn.execute(
            f"ALTER TABLE {SCHEMA}.artworks "
            "ADD COLUMN IF NOT EXISTS sold_price BIGINT")
        await conn.execute(
            f"ALTER TABLE {SCHEMA}.artworks "
            "ADD COLUMN IF NOT EXISTS sold_at TIMESTAMP")

        # Когда работа выходила в журнал. Нужна отметка, а не порядок:
        # работы добавляются в канал пачками и правятся задним числом,
        # и «следующая по номеру» однажды оказалась бы той, что уже
        # показывали. Повтор в журнале читатель замечает сразу.
        await conn.execute(
            f"ALTER TABLE {SCHEMA}.artworks "
            "ADD COLUMN IF NOT EXISTS announced_at TIMESTAMP")

        # Переходы по кнопкам: своя статистика, не зависящая от сети.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.link_clicks (
            id SERIAL PRIMARY KEY,
            section TEXT,
            host TEXT,
            title TEXT,
            clicked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")

        # Заявки на работы: кто, что, когда и ответили ли уже.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.art_requests (
            id SERIAL PRIMARY KEY,
            artwork_id INTEGER,
            user_id BIGINT,
            username TEXT,
            note TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")

        # 12. Товары Pro-Shop: пол + тип вещи, карточка со ссылкой на пост-источник
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.shop_items (
            id SERIAL PRIMARY KEY,
            gender TEXT,
            item_type TEXT,
            title TEXT,
            description TEXT,
            photo_file_id TEXT,
            link_url TEXT,
            source_key TEXT,
            added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
        # Индекс обычный, а не частичный: см. историю с recipes_source_key —
        # ON CONFLICT не умеет выводить частичный индекс без повтора предиката.
        await conn.execute(
            f"CREATE UNIQUE INDEX IF NOT EXISTS shop_items_source_uniq "
            f"ON {SCHEMA}.shop_items (source_key)"
        )

        # 13. Ежедневный индекс по странам: тон новостей + макропоказатели.
        # Копится по дням, чтобы считать динамику относительно вчера и недели.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.country_index (
            country TEXT,
            day DATE,
            tone REAL,
            fx REAL,
            inflation REAL,
            gdp_growth REAL,
            score REAL,
            PRIMARY KEY (country, day)
        )""")

        # 14. Посты из тематических каналов, разложенные по разделам бота.
        # Сейчас это генетика; таблица общая, чтобы так же подключить другие темы.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.articles (
            id SERIAL PRIMARY KEY,
            section TEXT,
            title TEXT,
            text_content TEXT,
            photo_file_id TEXT,
            video_file_id TEXT,
            link_url TEXT,
            source_key TEXT,
            added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
        await conn.execute(
            f"CREATE UNIQUE INDEX IF NOT EXISTS articles_source_uniq "
            f"ON {SCHEMA}.articles (source_key)"
        )

        # 15. Настройки, меняемые из бота (пароли разделов и прочее).
        # Нужны, чтобы владелец мог сменить пароль, не трогая Render.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )""")

        # 16. Путешествия: страна → локация → публикация.
        # Страна хранится на двух языках, чтобы кнопки читались и по-английски.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.travel_places (
            id SERIAL PRIMARY KEY,
            country_ru TEXT,
            country_en TEXT,
            place TEXT,
            text_content TEXT,
            photo_file_id TEXT,
            video_file_id TEXT,
            link_url TEXT,
            source_key TEXT,
            added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
        # Порядок мест внутри страны. Нужен отдельным столбцом: алфавит
        # ставит Авиньон перед Ниццей, а по стране осмысленнее двигаться
        # маршрутом — с юга на север.
        await conn.execute(
            f"ALTER TABLE {SCHEMA}.travel_places "
            "ADD COLUMN IF NOT EXISTS ordering INTEGER NOT NULL DEFAULT 0")
        # Номер поста в канале путешествий. Без него повторная выкладка
        # плодит копии вместо того, чтобы поправить уже вышедшее.
        await conn.execute(
            f"ALTER TABLE {SCHEMA}.travel_places "
            "ADD COLUMN IF NOT EXISTS channel_msg_id BIGINT")
        await conn.execute(
            f"CREATE UNIQUE INDEX IF NOT EXISTS travel_source_uniq "
            f"ON {SCHEMA}.travel_places (source_key)"
        )

        # 17. Кэш переводов. Перевод одного и того же поста не должен
        # заказываться заново при каждом открытии: это и деньги, и секунды
        # ожидания у читателя.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.translations (
            source TEXT,
            source_id INTEGER,
            field TEXT,
            lang TEXT,
            text TEXT,
            PRIMARY KEY (source, source_id, field, lang)
        )""")

        # 18. Посетители: кто заходил в бота. Telegram отдаёт имя, ник и язык
        # в каждом апдейте — храним, чтобы владелец видел аудиторию поимённо,
        # а не только обезличенные счётчики DAU/MAU.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.visitors (
            user_id BIGINT PRIMARY KEY,
            username TEXT,
            full_name TEXT,
            tg_language TEXT,
            first_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            actions INTEGER DEFAULT 0
        )""")

        # Восстанавливаем тех, кто заходил до появления этой таблицы: клики
        # писались в user_logs с самого начала. Имя подставится при следующем
        # заходе человека, а id, счётчик и даты видны сразу. DO NOTHING делает
        # вызов безопасным при каждом старте и не воскрешает удалённых через
        # /forget — у них вычищены и логи.
        await conn.execute(f"""
        INSERT INTO {SCHEMA}.visitors (user_id, first_seen, last_seen, actions)
        SELECT user_id, MIN(timestamp), MAX(timestamp), COUNT(*)
        FROM {SCHEMA}.user_logs GROUP BY user_id
        ON CONFLICT (user_id) DO NOTHING""")

        # 19. Единый журнал операций всех ботов и каналов.
        #
        # Три вида активов ведут себя по-разному, поэтому вид хранится отдельно
        # от кода валюты:
        #   • звёзды — не деньги, пока не выведены, и курс вывода плавает;
        #   • крипта — дробные суммы и цена меняется ежеминутно;
        #   • фиат — обычные деньги с курсом на дату.
        # amount_ils заполняется, только когда курс известен: пустое поле честнее
        # выдуманного пересчёта, а порог оборота считается по заполненным.
        #
        # owner заложен заранее: пока значение одно — ваше. Появятся чужие деньги
        # в этой таблице — это уже посредничество, для которого нужна лицензия,
        # и увидеть это лучше в структуре, чем постфактум.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {FINANCE_SCHEMA}.transactions (
            id SERIAL PRIMARY KEY,
            owner TEXT NOT NULL DEFAULT 'self',
            source TEXT NOT NULL,
            kind TEXT NOT NULL,
            asset TEXT NOT NULL,
            asset_kind TEXT NOT NULL,
            amount NUMERIC(24, 8) NOT NULL,
            amount_ils NUMERIC(20, 2),
            rate_ils NUMERIC(24, 8),
            rate_at DATE,
            category TEXT,
            note TEXT,
            external_id TEXT,
            occurred_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            recorded_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")
        # Индекс обычный, не частичный: ON CONFLICT не выводит частичный без
        # повтора предиката — на этом уже обжигались с рецептами. NULL в
        # external_id уникальность не нарушает, их Postgres считает различными.
        await conn.execute(
            f"CREATE UNIQUE INDEX IF NOT EXISTS transactions_source_external_uniq "
            f"ON {FINANCE_SCHEMA}.transactions (source, external_id)")
        await conn.execute(
            f"CREATE INDEX IF NOT EXISTS transactions_occurred_idx "
            f"ON {FINANCE_SCHEMA}.transactions (occurred_at)")

        # 20. Что уже ушло в дайджест-канал. Без этого материалы выходили бы
        # по кругу: источники общие с разделами бота и сами о публикации
        # ничего не знают.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.digest_log (
            section TEXT,
            item_id INTEGER,
            message_id BIGINT,
            published_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (section, item_id)
        )""")
        # Сколько раз материал выходил. Повтор — не сбой, а отдельный повод:
        # «приготовим лазанью? напоминаю рецепт» читается иначе, чем та же
        # публикация впервые. Счётчик нужен, чтобы отличать одно от другого.
        await conn.execute(
            f"ALTER TABLE {SCHEMA}.digest_log "
            "ADD COLUMN IF NOT EXISTS times INTEGER NOT NULL DEFAULT 1")

        # 21. Рекорды браузерной гонки. Ключ — игрок, а не заезд: в таблице
        # хранится лучший результат, а не история попыток.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.race_scores (
            user_id BIGINT PRIMARY KEY,
            name TEXT,
            best INTEGER NOT NULL DEFAULT 0,
            played INTEGER NOT NULL DEFAULT 0,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")

        # 21б. Рекорды тенниса — своя таблица, а не общая с гонкой: очки
        # там и тут считаются по-разному, и в одном списке они бы врали.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.tennis_scores (
            user_id BIGINT PRIMARY KEY,
            name TEXT,
            best INTEGER NOT NULL DEFAULT 0,
            played INTEGER NOT NULL DEFAULT 0,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")

        # 21в. Крестики-нолики. Поле в базе, а не в памяти процесса:
        # деплой посреди партии не должен её стирать, а сообщение с полем
        # живёт в чате неделями.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.xo_games (
            id SERIAL PRIMARY KEY,
            -- Без NOT NULL: у игры, отправленной в чужой чат, чата нет.
            -- Она живёт в сообщении и находится по inline_id.
            chat_id BIGINT,
            board TEXT NOT NULL DEFAULT '.........',
            turn TEXT NOT NULL DEFAULT 'X',
            inline_id TEXT,
            x_id BIGINT, o_id BIGINT,
            x_name TEXT, o_name TEXT,
            finished BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")

        # 21г. Шашки — так же, как крестики: доска живёт в сообщении
        # неделями и деплой посреди партии не должен её стирать.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.checkers_games (
            id SERIAL PRIMARY KEY,
            chat_id BIGINT, inline_id TEXT,
            board TEXT NOT NULL, turn TEXT NOT NULL DEFAULT 'w',
            sel INT DEFAULT -1, chain BOOLEAN DEFAULT FALSE, quiet INT DEFAULT 0,
            w_id BIGINT, w_name TEXT, b_id BIGINT, b_name TEXT,
            finished BOOLEAN DEFAULT FALSE, result TEXT,
            resigned BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
        for column in ("deadline TIMESTAMP", "timeout BOOLEAN DEFAULT FALSE",
                       "msg_id BIGINT", "w_left REAL DEFAULT 600",
                       "b_left REAL DEFAULT 600"):
            await conn.execute(f"ALTER TABLE {SCHEMA}.checkers_games "
                               f"ADD COLUMN IF NOT EXISTS {column}")

        # 21д. Что человек уже видел в языковых уроках. Сила карточки
        # растёт от верных ответов и падает от ошибок — по ней урок
        # решает, показывать слово как новое или как повторение.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.lang_progress (
            user_id BIGINT NOT NULL,
            card_id TEXT NOT NULL,
            strength SMALLINT NOT NULL DEFAULT 0,
            seen INTEGER NOT NULL DEFAULT 0,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (user_id, card_id)
        )""")

        # 21в. Проверка озвучки на слух. Машина огласовывает иврит с
        # ошибками, а слышно это только тому, кто на нём говорит: одна
        # запись на фразу и на проверяющего, повторный ответ её заменяет.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.lang_reviews (
            code TEXT NOT NULL,
            phrase TEXT NOT NULL,
            reviewer BIGINT NOT NULL,
            reviewer_name TEXT,
            verdict TEXT NOT NULL,
            note TEXT,
            voice_id TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (code, phrase, reviewer)
        )""")

        # 21д. Доступ к отдельным навыкам. Общая подписка открывала бы
        # человеку и то, за чем он не приходил: за иврит он платить готов,
        # за ИИ — нет. Поэтому доступ хранится по навыкам, а не одной
        # датой на всё.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.skill_access (
            user_id BIGINT NOT NULL,
            skill TEXT NOT NULL,
            expires_at TIMESTAMP NOT NULL,
            source TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (user_id, skill)
        )""")

        # 21г. Рекорды розыгрыша — самый длинный обмен ударами за гейм.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.rally_scores (
            user_id BIGINT PRIMARY KEY,
            name TEXT,
            best INTEGER NOT NULL DEFAULT 0,
            played INTEGER NOT NULL DEFAULT 0,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")

        await conn.execute(
            f"ALTER TABLE {SCHEMA}.xo_games ADD COLUMN IF NOT EXISTS inline_id TEXT")
        # Таблица, созданная раньше, требует chat_id — и игра в чужом чате
        # не заводилась вовсе: «Поле не создалось».
        await conn.execute(
            f"ALTER TABLE {SCHEMA}.xo_games ALTER COLUMN chat_id DROP NOT NULL")

        # 22. Мультфильмы: хранится раскадровка, а не видео — она занимает
        # килобайты и проигрывается заново на каждом устройстве.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.cartoons (
            id SERIAL PRIMARY KEY,
            user_id BIGINT,
            story TEXT,
            board TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")

        # 23. Нарисованные кадры к сценам. Хранятся в базе, а не файлами:
        # своего файлового хранилища у сервиса нет, а кадр нужен ровно там же,
        # где раскадровка, и живёт ровно столько же.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.cartoon_frames (
            cartoon_id INTEGER NOT NULL,
            scene_index INTEGER NOT NULL,
            mime TEXT NOT NULL DEFAULT 'image/png',
            data BYTEA NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (cartoon_id, scene_index)
        )""")

        # 24. Достопримечательности внутри города. Отдельный уровень нужен
        # затем, что город — это не один рассказ: в Минске проспект,
        # Троицкое предместье и ратуша это три разных повода для поста.
        #
        # visited отделяет то, где владелец действительно был, от того, что
        # в городе просто есть: канал от первого лица и справочник — разные
        # вещи, и путать их нельзя.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.travel_spots (
            id SERIAL PRIMARY KEY,
            place_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            lower_name TEXT GENERATED ALWAYS AS (lower(name)) STORED,
            text_content TEXT,
            photo_file_id TEXT,
            art BYTEA,
            art_mime TEXT,
            visited BOOLEAN NOT NULL DEFAULT FALSE,
            ordering INTEGER NOT NULL DEFAULT 0,
            channel_msg_id BIGINT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (place_id, lower_name)
        )""")
        # Адрес и сайт добавлены позже: пост без них — заметка, с ними —
        # повод дойти. Часы работы намеренно не храним: они устаревают,
        # а ссылка на сайт остаётся верной.
        await conn.execute(
            f"ALTER TABLE {SCHEMA}.travel_spots ADD COLUMN IF NOT EXISTS address TEXT")
        await conn.execute(
            f"ALTER TABLE {SCHEMA}.travel_spots ADD COLUMN IF NOT EXISTS url TEXT")

        # 25. Персонажи, нарисованные самими пользователями. Каждый видит и
        # использует только своих: чужой рисунок в своей истории — не то, что
        # человек ожидает увидеть, и не то, на что он давал согласие.
        # lower_name — вычисляемый столбец: он и держит уникальность имени,
        # потому что ON CONFLICT по выражению Postgres вывести не может.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.own_characters (
            id SERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL,
            -- Случайный адрес вместо порядкового номера: картинку забирает
            -- тег <img> на странице, приложить к нему подпись Telegram
            -- нельзя, а номер подбирается перебором за минуту.
            token TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            lower_name TEXT GENERATED ALWAYS AS (lower(name)) STORED,
            kind TEXT NOT NULL DEFAULT 'character',
            mime TEXT NOT NULL DEFAULT 'image/jpeg',
            data BYTEA NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (user_id, lower_name)
        )""")

        # 26. Отклики читателей на посты канала. Один человек — один голос
        # на пост, поэтому ключ составной: повторное нажатие не накручивает
        # счётчик, а снимает голос.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.post_votes (
            section TEXT NOT NULL,
            item_id INTEGER NOT NULL,
            user_id BIGINT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (section, item_id, user_id)
        )""")

        # 27. Анкеты поиска партнёра для игры
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.game_partners (
            id SERIAL PRIMARY KEY,
            sport TEXT,
            city TEXT,
            level TEXT,
            available_time TEXT,
            username TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")

        # 28. Календари. Один календарь — одна семья или один человек:
        # события чужого календаря не видны никому снаружи, включая владельца
        # бота. Подписку продлевает тот, кому календарь передан, — до её конца
        # календарь пишущий, после — только для чтения.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.plan_spaces (
            id SERIAL PRIMARY KEY,
            title TEXT NOT NULL,
            owner_id BIGINT NOT NULL,
            owner_name TEXT,
            invite_code TEXT UNIQUE,
            paid_until DATE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            closed BOOLEAN DEFAULT FALSE
        )""")

        # 29. Кто состоит в календаре. Владелец тоже участник — иначе при
        # смене владельца пришлось бы чинить его собственный доступ.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.plan_members (
            space_id INTEGER NOT NULL REFERENCES {SCHEMA}.plan_spaces(id) ON DELETE CASCADE,
            user_id BIGINT NOT NULL,
            user_name TEXT,
            role TEXT DEFAULT 'member',
            joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (space_id, user_id)
        )""")

        # 30. События календаря. Одно событие — одна строка, даже если оно
        # повторяется: правило повтора лежит рядом, а отдельные вхождения
        # разворачиваются уже при показе. Иначе годовая еженедельная серия
        # это полсотни строк, и перенос серии — полсотни правок.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.plan_events (
            id SERIAL PRIMARY KEY,
            space_id INTEGER NOT NULL DEFAULT 0,
            title TEXT NOT NULL,
            description TEXT DEFAULT '',
            starts_at TIMESTAMP NOT NULL,
            duration_min INTEGER NOT NULL DEFAULT 60,
            repeat_rule TEXT,
            repeat_until DATE,
            created_by BIGINT NOT NULL,
            created_by_name TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            cancelled BOOLEAN DEFAULT FALSE
        )""")
        # Если таблица досталась от версии без разделения на календари —
        # CREATE TABLE IF NOT EXISTS колонку не дорисует.
        await conn.execute(
            f"ALTER TABLE {SCHEMA}.plan_events "
            "ADD COLUMN IF NOT EXISTS space_id INTEGER NOT NULL DEFAULT 0")

        # 31. Отклонения отдельных вхождений серии: одно занятие перенесли
        # или отменили, остальные идут по расписанию. Ключ — дата вхождения
        # ПО ИСХОДНОМУ расписанию: только она не меняется, когда занятие
        # двигают повторно.
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.plan_overrides (
            event_id INTEGER NOT NULL REFERENCES {SCHEMA}.plan_events(id) ON DELETE CASCADE,
            occur_date DATE NOT NULL,
            moved_to TIMESTAMP,
            duration_min INTEGER,
            changed_by BIGINT,
            changed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (event_id, occur_date)
        )""")

    logging.info("PostgreSQL: таблицы инициализированы")


# --- ФУНКЦИИ ДЛЯ РАБОТЫ С ЯЗЫКАМИ ПОЛЬЗОВАТЕЛЕЙ ---

async def set_user_language(user_id: int, lang: str):
    """Сохраняет выбранный язык пользователя. Недоступность БД не должна ломать бота."""
    _lang_cache[user_id] = lang
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"INSERT INTO {SCHEMA}.users (user_id, lang) VALUES ($1, $2) "
                "ON CONFLICT (user_id) DO UPDATE SET lang = EXCLUDED.lang",
                user_id, lang
            )
    except Exception as e:
        logging.error(f"БД недоступна, язык сохранён только в памяти процесса: {e}")

async def get_user_language(user_id: int) -> str:
    """Получает сохранённый язык пользователя.

    Порядок: база → кэш в памяти → английский по умолчанию. Ошибка БД здесь
    НЕ пробрасывается наружу: этот вызов стоит первой строкой почти в каждом
    хендлере, и исключение делало неработающим всё меню целиком.
    """
    # Кэш проверяем ПЕРВЫМ. Эта функция стоит в начале почти каждого хендлера и
    # ещё раз в middleware аналитики: без кэша получалось по два обращения к базе
    # на каждое нажатие, а по внешнему адресу это заметная задержка отклика.
    cached = _lang_cache.get(user_id)
    if cached:
        return cached

    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(f"SELECT lang FROM {SCHEMA}.users WHERE user_id = $1", user_id)
        if row:
            _lang_cache[user_id] = row["lang"]
            return row["lang"]
    except Exception as e:
        logging.error(f"БД недоступна при чтении языка, работаем из памяти: {e}")

    return "en"


# --- ФУНКЦИИ ДЛЯ РАБОТЫ С ПОДПИСКАМИ ---

async def toggle_alert(user_id: int, match_id: str, tour: str,
                       title: str, starts_at):
    """Ставит или снимает напоминание. Возвращает (поставлено ли, всего у матча).

    Повторное нажатие снимает: кнопка, которую нельзя отжать, ловит
    случайное касание и потом присылает то, чего не просили.
    """
    # Колонка starts_at объявлена как TIMESTAMP без пояса, а сюда приходит
    # время с поясом (UTC от источника). asyncpg на этом падает изнутри —
    # ошибка глоталась, напоминание не записывалось, и кнопка отвечала
    # «снято». Приводим к наивному UTC.
    if starts_at is not None and starts_at.tzinfo is not None:
        starts_at = starts_at.astimezone(timezone.utc).replace(tzinfo=None)

    async def write():
        pool = await get_pool()
        async with pool.acquire() as conn:
            gone = await conn.execute(
                f"DELETE FROM {SCHEMA}.match_alerts WHERE user_id = $1 AND match_id = $2",
                user_id, match_id)
            added = not gone.endswith("1")
            if added:
                await conn.execute(
                    f"INSERT INTO {SCHEMA}.match_alerts "
                    "(user_id, match_id, tour, title, starts_at) "
                    "VALUES ($1, $2, $3, $4, $5) ON CONFLICT DO NOTHING",
                    user_id, match_id, tour, title, starts_at)
            total = await conn.fetchval(
                f"SELECT COUNT(*) FROM {SCHEMA}.match_alerts WHERE match_id = $1",
                match_id)
        return added, total

    try:
        return await retry_write("напоминание", write)
    except Exception as e:
        # None, а не False: «не сохранилось» и «снято» — разные вещи, и
        # читателю надо сказать правду.
        logging.error(f"Напоминание не сохранено: {e}")
        note_error("напоминание", e)
        return None, 0


async def add_show_match(players: str, event: str, starts_at, watch: str):
    """Номер нового выставочного матча; None — не сохранилось."""
    async def write():
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetchval(
                f"INSERT INTO {SCHEMA}.show_matches "
                "(players, event, starts_at, watch) VALUES ($1, $2, $3, $4) "
                "RETURNING id", players, event, starts_at, watch)

    try:
        return await retry_write("выставочный матч", write)
    except Exception as e:
        logging.error(f"Выставочный матч не сохранён: {e}")
        note_error("выставочный матч", e)
        return None


async def show_match(show_id: int):
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT players, event, starts_at, watch FROM {SCHEMA}.show_matches "
                "WHERE id = $1", show_id)
        return dict(row) if row else None
    except Exception as e:
        logging.error(f"Выставочный матч не прочитан: {e}")
        return None


async def claim_show_match(show_id: int):
    """Отметить «в канале» и вернуть матч. None — уже выпущен."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"UPDATE {SCHEMA}.show_matches SET posted = TRUE "
                "WHERE id = $1 AND NOT posted "
                "RETURNING players, event, starts_at, watch", show_id)
        return dict(row) if row else None
    except Exception as e:
        logging.error(f"Выставочный матч не отмечен: {e}")
        return None


async def release_show_match(show_id: int) -> None:
    """Пост не ушёл — снять отметку, чтобы кнопка сработала ещё раз."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"UPDATE {SCHEMA}.show_matches SET posted = FALSE WHERE id = $1",
                show_id)
    except Exception as e:
        logging.error(f"Отметка выставочного матча не снята: {e}")


async def timeless_alerts() -> int:
    """Сколько подписок висит без времени начала.

    Планировщик их не возьмёт никогда: выборка идёт по времени, а его
    нет. Для читателя это выглядит как «подписался и ничего не пришло»,
    и по одной записи в списке последних это не видно — нужен счёт.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return int(await conn.fetchval(
                f"SELECT COUNT(*) FROM {SCHEMA}.match_alerts "
                "WHERE NOT sent AND starts_at IS NULL") or 0)
    except Exception as e:
        logging.error(f"Подписки без времени не сосчитались: {e}")
        return 0


async def drop_timeless_alerts(older_than_hours: int = 48) -> int:
    """Убрать безнадёжные подписки без времени начала.

    Матч, которого нет в табличке вторые сутки, уже не появится: сетка
    ушла вперёд. Такая запись не сработает, но будет вечно считаться
    ожидающей — и прятать настоящие проблемы за своим числом.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            done = await conn.execute(
                f"DELETE FROM {SCHEMA}.match_alerts "
                "WHERE NOT sent AND starts_at IS NULL "
                f"AND created_at < NOW() - ($1 || ' hours')::interval",
                str(older_than_hours))
        return int(done.rsplit(" ", 1)[-1]) if done else 0
    except Exception as e:
        logging.error(f"Безнадёжные подписки не убрались: {e}")
        return 0


async def alert_exists(user_id: int, match_id: str) -> bool:
    """Стоит ли уже напоминание на этот матч.

    Нужна там, где нажатие нельзя выполнить вслепую: на матч без
    известного времени подписаться нельзя, а вот снять с него старую
    подписку — можно и нужно, иначе кнопка перестаёт отжиматься.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return bool(await conn.fetchval(
                f"SELECT 1 FROM {SCHEMA}.match_alerts "
                "WHERE user_id = $1 AND match_id = $2", user_id, match_id))
    except Exception as e:
        logging.error(f"Напоминание не проверилось: {e}")
        return False


async def ensure_alert(user_id: int, match_id: str, tour: str,
                       title: str, starts_at):
    """Включить напоминание, не выключая уже включённое.

    toggle_alert здесь не годится: холодный читатель нажимает кнопку в
    канале (запись создаётся), а потом открывает бота по ссылке — второй
    вызов снял бы то, ради чего он пришёл.
    """
    if starts_at is not None and starts_at.tzinfo is not None:
        starts_at = starts_at.astimezone(timezone.utc).replace(tzinfo=None)
    async def write():
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"INSERT INTO {SCHEMA}.match_alerts "
                "(user_id, match_id, tour, title, starts_at) "
                "VALUES ($1, $2, $3, $4, $5) "
                "ON CONFLICT (user_id, match_id) DO UPDATE "
                "SET starts_at = EXCLUDED.starts_at, sent = FALSE",
                user_id, match_id, tour, title, starts_at)
        return True

    try:
        return await retry_write("напоминание из бота", write)
    except Exception as e:
        logging.error(f"Напоминание не включено: {e}")
        note_error("напоминание из бота", e)
        return None


async def drop_alert(user_id: int, match_id: str) -> bool:
    """Снять напоминание. True — оно было и снято."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            gone = await conn.execute(
                f"DELETE FROM {SCHEMA}.match_alerts "
                "WHERE user_id = $1 AND match_id = $2", user_id, match_id)
        return gone.endswith("1")
    except Exception as e:
        logging.error(f"Напоминание не снято: {e}")
        return False


async def pending_matches():
    """[(match_id, tour)] матчей, о которых ещё предстоит напомнить"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT DISTINCT match_id, tour FROM {SCHEMA}.match_alerts "
                "WHERE NOT sent")
        return [(r["match_id"], r["tour"]) for r in rows]
    except Exception as e:
        logging.error(f"Ожидающие напоминания недоступны: {e}")
        return []


# ---------------------------------------------------------------------
# Розыгрыши на мероприятии
# ---------------------------------------------------------------------


async def draw_event_create(slug: str, title: str, event_date=None,
                            prizes: int = 3, rules: str = None):
    """Завести мероприятие. Возвращает id либо None."""
    pool = await get_pool()
    if not pool:
        return None
    try:
        async with pool.acquire() as conn:
            return await conn.fetchval(
                f"""INSERT INTO {SCHEMA}.draw_events
                    (slug, title, event_date, prizes, rules)
                    VALUES ($1, $2, $3, $4, $5)
                    ON CONFLICT (slug) DO UPDATE SET
                        title = EXCLUDED.title,
                        event_date = EXCLUDED.event_date,
                        prizes = EXCLUDED.prizes,
                        rules = EXCLUDED.rules
                    RETURNING id""",
                slug, title, event_date, int(prizes), rules)
    except Exception as e:
        logging.error(f"Мероприятие {slug} не завелось: {e}")
        return None


async def draw_event(slug: str = None, event_id: int = None):
    pool = await get_pool()
    if not pool:
        return None
    try:
        async with pool.acquire() as conn:
            if event_id is not None:
                row = await conn.fetchrow(
                    f"SELECT * FROM {SCHEMA}.draw_events WHERE id = $1", event_id)
            else:
                row = await conn.fetchrow(
                    f"SELECT * FROM {SCHEMA}.draw_events WHERE slug = $1", slug)
        return dict(row) if row else None
    except Exception as e:
        logging.warning(f"Мероприятие не прочиталось: {e}")
        return None


async def draw_join(event_id: int, user_id: int) -> bool:
    """Зритель вошёл по QR. Повторный вход — не ошибка."""
    pool = await get_pool()
    if not pool:
        return False
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                f"INSERT INTO {SCHEMA}.draw_members (event_id, user_id) "
                f"VALUES ($1, $2) ON CONFLICT DO NOTHING",
                event_id, user_id)
        return True
    except Exception as e:
        logging.warning(f"Вход на мероприятие {event_id} не записался: {e}")
        return False


async def draw_members(event_id: int):
    pool = await get_pool()
    if not pool:
        return []
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT user_id FROM {SCHEMA}.draw_members WHERE event_id = $1",
                event_id)
        return [r["user_id"] for r in rows]
    except Exception as e:
        logging.warning(f"Участники {event_id} не прочитались: {e}")
        return []


async def draw_poll_open(event_id: int, question: str, option_a: str,
                         option_b: str, closes_at, match_id: str = None,
                         opens_at=None):
    """Завести вопрос.

    opens_at — минута начала матча: до неё вопрос никому не уходит.
    Расписание заводится заранее, целым списком, а рассылает его
    планировщик по времени.
    """
    pool = await get_pool()
    if not pool:
        return None
    try:
        async with pool.acquire() as conn:
            return await conn.fetchval(
                f"""INSERT INTO {SCHEMA}.draw_polls
                    (event_id, match_id, question, option_a, option_b,
                     closes_at, opens_at)
                    VALUES ($1, $2, $3, $4, $5, $6, COALESCE($7, NOW()))
                    RETURNING id""",
                event_id, match_id, question, option_a, option_b,
                closes_at, opens_at)
    except Exception as e:
        logging.error(f"Вопрос не открылся: {e}")
        return None


async def draw_poll(poll_id: int):
    pool = await get_pool()
    if not pool:
        return None
    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT * FROM {SCHEMA}.draw_polls WHERE id = $1", poll_id)
        return dict(row) if row else None
    except Exception as e:
        logging.warning(f"Вопрос {poll_id} не прочитался: {e}")
        return None


async def draw_answer(poll_id: int, user_id: int, side: int) -> str:
    """Принять ответ. Возвращает «принят», «закрыт» или «ошибка».

    Окно проверяется В БАЗЕ, а не в коде: часы приложения и часы базы
    расходятся, а спор «я успел» решается именно здесь.

    ОТВЕТ ОКОНЧАТЕЛЕН. Раньше внутри окна его можно было переставить, и
    я считала это правом зрителя. Но в опубликованных правилах написано
    «ответ менять нельзя», а код обязан следовать правилам, а не
    наоборот: иначе один участник поменяет, другой не станет, и конкурс
    развалится на спор о том, что было написано.
    """
    pool = await get_pool()
    if not pool:
        return "ошибка"
    try:
        async with pool.acquire() as conn:
            open_now = await conn.fetchval(
                f"SELECT NOT closed AND NOW() < closes_at "
                f"FROM {SCHEMA}.draw_polls WHERE id = $1", poll_id)
            if open_now is None:
                return "ошибка"
            if not open_now:
                return "закрыт"
            status = await conn.execute(
                f"INSERT INTO {SCHEMA}.draw_answers (poll_id, user_id, side) "
                f"VALUES ($1, $2, $3) "
                f"ON CONFLICT (poll_id, user_id) DO NOTHING",
                poll_id, user_id, int(side))
        # asyncpg возвращает «INSERT 0 1», если строка легла, и
        # «INSERT 0 0», если такой ответ уже был
        if status and status.endswith(" 0"):
            return "уже отвечено"
        return "принят"
    except Exception as e:
        logging.error(f"Ответ на вопрос {poll_id} не записался: {e}")
        return "ошибка"


async def draw_polls_to_send():
    """Опросы, которым пора уходить участникам: время пришло, не разосланы."""
    pool = await get_pool()
    if not pool:
        return []
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""SELECT p.*, e.title AS event_title
                    FROM {SCHEMA}.draw_polls p
                    JOIN {SCHEMA}.draw_events e ON e.id = p.event_id
                    WHERE NOT p.sent AND NOW() >= p.opens_at
                      AND e.status = 'open'
                    ORDER BY p.opens_at""")
        return [dict(r) for r in rows]
    except Exception as e:
        logging.warning(f"Список опросов к рассылке не пришёл: {e}")
        return []


async def draw_poll_open_now(poll_id: int, minutes: int) -> bool:
    """Открыть вопрос немедленно, не дожидаясь времени из расписания.

    Нужно и на репетиции, и на площадке: матч начался раньше или
    позже написанного, и ждать назначенной минуты незачем — люди уже
    смотрят на корт.
    """
    pool = await get_pool()
    if not pool:
        return False
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                f"""UPDATE {SCHEMA}.draw_polls SET
                    opens_at = NOW(),
                    closes_at = NOW() + ($2 || ' minutes')::interval,
                    closed = FALSE
                    WHERE id = $1""",
                poll_id, str(int(minutes)))
        return True
    except Exception as e:
        logging.error(f"Вопрос {poll_id} не открылся: {e}")
        return False


async def draw_poll_mark_sent(poll_id: int) -> None:
    pool = await get_pool()
    if not pool:
        return
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                f"UPDATE {SCHEMA}.draw_polls SET sent = TRUE WHERE id = $1",
                poll_id)
    except Exception as e:
        logging.warning(f"Опрос {poll_id} не отмечен разосланным: {e}")


async def draw_polls_of_event(event_id: int):
    pool = await get_pool()
    if not pool:
        return []
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT * FROM {SCHEMA}.draw_polls WHERE event_id = $1 "
                f"ORDER BY opens_at", event_id)
        return [dict(r) for r in rows]
    except Exception as e:
        logging.warning(f"Опросы мероприятия {event_id} не прочитались: {e}")
        return []


async def draw_all_guessed(event_id: int):
    """Кто угадал ВСЕ разобранные вопросы. [(user_id, сколько, когда)].

    Считаем только вопросы с известным исходом: пока владелица не
    отметила победителя матча, вопрос в зачёт не идёт.
    """
    pool = await get_pool()
    if not pool:
        return []
    try:
        async with pool.acquire() as conn:
            total = await conn.fetchval(
                f"SELECT COUNT(*) FROM {SCHEMA}.draw_polls "
                f"WHERE event_id = $1 AND correct IS NOT NULL", event_id)
            if not total:
                return []
            rows = await conn.fetch(
                f"""SELECT a.user_id,
                           COUNT(*) FILTER (WHERE a.side = p.correct) AS hits,
                           MAX(a.answered_at) AS last_at
                    FROM {SCHEMA}.draw_answers a
                    JOIN {SCHEMA}.draw_polls p ON p.id = a.poll_id
                    WHERE p.event_id = $1 AND p.correct IS NOT NULL
                    GROUP BY a.user_id
                    HAVING COUNT(*) FILTER (WHERE a.side = p.correct) = $2
                    ORDER BY last_at ASC""",
                event_id, total)
        return [(r["user_id"], r["hits"], r["last_at"]) for r in rows]
    except Exception as e:
        logging.warning(f"Угадавшие всё ({event_id}) не посчитались: {e}")
        return []


async def draw_poll_counts(poll_id: int):
    pool = await get_pool()
    if not pool:
        return (0, 0)
    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT COUNT(*) FILTER (WHERE side = 0) AS a, "
                f"COUNT(*) FILTER (WHERE side = 1) AS b "
                f"FROM {SCHEMA}.draw_answers WHERE poll_id = $1", poll_id)
        return (row["a"], row["b"]) if row else (0, 0)
    except Exception as e:
        logging.warning(f"Голоса вопроса {poll_id} не посчитались: {e}")
        return (0, 0)


async def draw_polls_due():
    """Вопросы, у которых вышло время, но отметки о закрытии ещё нет."""
    pool = await get_pool()
    if not pool:
        return []
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT * FROM {SCHEMA}.draw_polls "
                f"WHERE NOT closed AND NOW() >= closes_at")
        return [dict(r) for r in rows]
    except Exception as e:
        logging.warning(f"Закрывать нечего — список не пришёл: {e}")
        return []


async def draw_poll_close(poll_id: int, correct: int = None) -> None:
    """Закрыть приём и, если исход известен, записать верный ответ."""
    pool = await get_pool()
    if not pool:
        return
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                f"UPDATE {SCHEMA}.draw_polls SET closed = TRUE, "
                f"correct = COALESCE($2, correct) WHERE id = $1",
                poll_id, None if correct is None else int(correct))
    except Exception as e:
        logging.warning(f"Вопрос {poll_id} не закрылся: {e}")


async def draw_standings(event_id: int):
    """Таблица мероприятия: [(user_id, угадано, когда закрыл последний)].

    Сортировка — по числу угаданных, а при равенстве по времени
    последнего ответа: решился раньше — выше. Это не приз, а порядок в
    таблице; одинаковые суммы разводит уже сетка.
    """
    pool = await get_pool()
    if not pool:
        return []
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""SELECT a.user_id,
                           COUNT(*) FILTER (WHERE a.side = p.correct) AS hits,
                           MAX(a.answered_at) AS last_at
                    FROM {SCHEMA}.draw_answers a
                    JOIN {SCHEMA}.draw_polls p ON p.id = a.poll_id
                    WHERE p.event_id = $1 AND p.correct IS NOT NULL
                    GROUP BY a.user_id
                    ORDER BY hits DESC, last_at ASC""",
                event_id)
        return [(r["user_id"], r["hits"], r["last_at"]) for r in rows]
    except Exception as e:
        logging.warning(f"Таблица мероприятия {event_id} не собралась: {e}")
        return []


async def draw_winners_set(event_id: int, ordered: list) -> bool:
    """Записать призёров по порядку мест. ordered — [(user_id, имя), ...]."""
    pool = await get_pool()
    if not pool:
        return False
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    f"DELETE FROM {SCHEMA}.draw_winners WHERE event_id = $1",
                    event_id)
                for index, (user_id, name) in enumerate(ordered, start=1):
                    await conn.execute(
                        f"""INSERT INTO {SCHEMA}.draw_winners
                            (event_id, place, user_id, name)
                            VALUES ($1, $2, $3, $4)""",
                        event_id, index, user_id, name)
        return True
    except Exception as e:
        logging.error(f"Призёры {event_id} не записались: {e}")
        return False


async def draw_winners(event_id: int):
    """[(место, user_id, имя, оповещён)] по возрастанию места"""
    pool = await get_pool()
    if not pool:
        return []
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT place, user_id, name, notified FROM {SCHEMA}.draw_winners "
                f"WHERE event_id = $1 ORDER BY place", event_id)
        return [(r["place"], r["user_id"], r["name"], r["notified"])
                for r in rows]
    except Exception as e:
        logging.warning(f"Призёры {event_id} не прочитались: {e}")
        return []


async def draw_winner_notified(event_id: int, user_id: int) -> None:
    pool = await get_pool()
    if not pool:
        return
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                f"UPDATE {SCHEMA}.draw_winners SET notified = TRUE "
                f"WHERE event_id = $1 AND user_id = $2", event_id, user_id)
    except Exception as e:
        logging.warning(f"Отметка об оповещении не легла: {e}")


async def draw_events_list(limit: int = 10):
    pool = await get_pool()
    if not pool:
        return []
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT id, slug, title, event_date, status "
                f"FROM {SCHEMA}.draw_events ORDER BY id DESC LIMIT $1", limit)
        return [dict(r) for r in rows]
    except Exception as e:
        logging.warning(f"Список мероприятий не пришёл: {e}")
        return []


async def draw_prize_set(event_id: int, place: int, photo_file_id: str,
                         caption: str = None) -> bool:
    pool = await get_pool()
    if not pool:
        return False
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                f"""INSERT INTO {SCHEMA}.draw_prizes
                    (event_id, place, photo_file_id, caption)
                    VALUES ($1, $2, $3, $4)
                    ON CONFLICT (event_id, place) DO UPDATE SET
                        photo_file_id = EXCLUDED.photo_file_id,
                        caption = EXCLUDED.caption""",
                event_id, int(place), photo_file_id, caption)
        return True
    except Exception as e:
        logging.error(f"Приз за {place} место не сохранился: {e}")
        return False


async def draw_prizes(event_id: int):
    """{место: {фото, подпись}}"""
    pool = await get_pool()
    if not pool:
        return {}
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT place, photo_file_id, caption FROM {SCHEMA}.draw_prizes "
                f"WHERE event_id = $1 ORDER BY place", event_id)
        return {r["place"]: {"photo": r["photo_file_id"],
                             "caption": r["caption"]} for r in rows}
    except Exception as e:
        logging.warning(f"Призы {event_id} не прочитались: {e}")
        return {}


async def draw_event_update(event_id: int, **fields) -> bool:
    """Поменять поля мероприятия. Имена колонок — из белого списка:
    они приходят из кода, но подставлять их в SQL без проверки нельзя."""
    # Переменная намеренно НЕ называется allowed: под этим именем в
    # файле уже живёт белый список полей картины, и тест ищет его по
    # первому вхождению в исходнике. Второй такой же набор отобрал бы
    # у него якорь — что однажды уже и случилось.
    editable = {"title", "event_date", "prizes", "rules", "status",
                "meet_at", "meet_place", "meet_photo", "final_photo",
                "channel_id"}
    fields = {k: v for k, v in fields.items() if k in editable}
    if not fields:
        return False
    pool = await get_pool()
    if not pool:
        return False
    try:
        names = list(fields)
        sets = ", ".join(f"{n} = ${i + 2}" for i, n in enumerate(names))
        async with pool.acquire() as conn:
            await conn.execute(
                f"UPDATE {SCHEMA}.draw_events SET {sets} WHERE id = $1",
                event_id, *[fields[n] for n in names])
        return True
    except Exception as e:
        logging.error(f"Мероприятие {event_id} не обновилось: {e}")
        return False


async def draw_chat_add(event_id: int, user_id: int, from_owner: bool,
                        text: str = None, photo_file_id: str = None) -> bool:
    pool = await get_pool()
    if not pool:
        return False
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                f"""INSERT INTO {SCHEMA}.draw_chat
                    (event_id, user_id, from_owner, text, photo_file_id)
                    VALUES ($1, $2, $3, $4, $5)""",
                event_id, user_id, bool(from_owner), text, photo_file_id)
        return True
    except Exception as e:
        logging.warning(f"Сообщение в переписку не легло: {e}")
        return False


async def draw_chat_thread(event_id: int, user_id: int, limit: int = 30):
    """Нить переписки с одним человеком, от старых к новым."""
    pool = await get_pool()
    if not pool:
        return []
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""SELECT from_owner, text, photo_file_id, created_at
                    FROM {SCHEMA}.draw_chat
                    WHERE event_id = $1 AND user_id = $2
                    ORDER BY created_at DESC LIMIT $3""",
                event_id, user_id, int(limit))
        return [dict(r) for r in reversed(rows)]
    except Exception as e:
        logging.warning(f"Нить переписки не прочиталась: {e}")
        return []


# ---------------------------------------------------------------------
# Сетка розыгрыша
# ---------------------------------------------------------------------


async def bracket_create(event_id: int, slots: list, size: int,
                         round_minutes: int = 10):
    """Завести сетку и расставить первый круг.

    slots — уже разложенные места (draw_bracket.seed_slots), где None
    означает пропуск круга. Порядок важен: по нему считаются пары.
    """
    pool = await get_pool()
    if not pool:
        return None
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                bracket_id = await conn.fetchval(
                    f"""INSERT INTO {SCHEMA}.draw_brackets
                        (event_id, size, round_closes_at)
                        VALUES ($1, $2, NOW() + ($3 || ' minutes')::interval)
                        RETURNING id""",
                    event_id, int(size), str(int(round_minutes)))
                for position, user_id in enumerate(slots):
                    await conn.execute(
                        f"""INSERT INTO {SCHEMA}.draw_bracket_slots
                            (bracket_id, round_no, slot, user_id, seed)
                            VALUES ($1, 1, $2, $3, $4)""",
                        bracket_id, position, user_id,
                        None if user_id is None else position)
        return bracket_id
    except Exception as e:
        logging.error(f"Сетка для {event_id} не создалась: {e}")
        return None


async def bracket_of_event(event_id: int):
    """Последняя сетка мероприятия — для выгрузки по требованию."""
    pool = await get_pool()
    if not pool:
        return None
    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT * FROM {SCHEMA}.draw_brackets WHERE event_id = $1 "
                f"ORDER BY id DESC LIMIT 1", event_id)
        return dict(row) if row else None
    except Exception as e:
        logging.warning(f"Сетка мероприятия {event_id} не нашлась: {e}")
        return None


async def bracket_get(bracket_id: int):
    pool = await get_pool()
    if not pool:
        return None
    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT * FROM {SCHEMA}.draw_brackets WHERE id = $1", bracket_id)
        return dict(row) if row else None
    except Exception as e:
        logging.warning(f"Сетка {bracket_id} не прочиталась: {e}")
        return None


async def bracket_slots(bracket_id: int, round_no: int):
    """Места круга по порядку. None на месте — пропуск круга."""
    pool = await get_pool()
    if not pool:
        return []
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT slot, user_id FROM {SCHEMA}.draw_bracket_slots "
                f"WHERE bracket_id = $1 AND round_no = $2 ORDER BY slot",
                bracket_id, int(round_no))
        return [r["user_id"] for r in rows]
    except Exception as e:
        logging.warning(f"Места круга не прочитались: {e}")
        return []


async def bracket_round_scores(bracket_id: int):
    """{участник: лучшая попытка за ОТКРЫТЫЙ круг}.

    Берём максимум за окно круга, а не личный рекорд: иначе участник со
    старым рекордом проходил бы, не притронувшись к телефону. Кто не
    играл — в словаре его нет, и по правилам сетки он проигрывает тому,
    кто играл.
    """
    pool = await get_pool()
    if not pool:
        return {}
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""SELECT a.user_id, MAX(a.score) AS best
                    FROM {SCHEMA}.rally_attempts a
                    JOIN {SCHEMA}.draw_brackets b ON b.id = $1
                    JOIN {SCHEMA}.draw_bracket_slots s
                      ON s.bracket_id = b.id AND s.round_no = b.round_no
                     AND s.user_id = a.user_id
                    WHERE a.made_at >= b.round_opened_at
                      AND a.made_at < b.round_closes_at
                    GROUP BY a.user_id""",
                bracket_id)
        return {r["user_id"]: r["best"] for r in rows}
    except Exception as e:
        logging.warning(f"Счёт круга {bracket_id} не собрался: {e}")
        return {}


async def bracket_round_totals(bracket_id: int):
    """{участник: СУММА всех его попыток за открытый круг}.

    Нужна как тайбрейк при равном лучшем результате. Решать исход игры
    по тому, кто раньше нажал кнопку в другом конкурсе, нечестно: человек
    отыграл круг и проиграл бы за чужое действие. Сумма попыток — тоже
    игра, просто другая её сторона: кто играл дольше и ровнее.
    """
    pool = await get_pool()
    if not pool:
        return {}
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""SELECT a.user_id, SUM(a.score) AS total
                    FROM {SCHEMA}.rally_attempts a
                    JOIN {SCHEMA}.draw_brackets b ON b.id = $1
                    JOIN {SCHEMA}.draw_bracket_slots s
                      ON s.bracket_id = b.id AND s.round_no = b.round_no
                     AND s.user_id = a.user_id
                    WHERE a.made_at >= b.round_opened_at
                      AND a.made_at < b.round_closes_at
                    GROUP BY a.user_id""",
                bracket_id)
        return {r["user_id"]: r["total"] for r in rows}
    except Exception as e:
        logging.warning(f"Суммы круга {bracket_id} не собрались: {e}")
        return {}


async def bracket_seeds(bracket_id: int):
    """{участник: посев} — нужен, когда счёт равный или не играл никто."""
    pool = await get_pool()
    if not pool:
        return {}
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT user_id, seed FROM {SCHEMA}.draw_bracket_slots "
                f"WHERE bracket_id = $1 AND round_no = 1 "
                f"AND user_id IS NOT NULL", bracket_id)
        return {r["user_id"]: r["seed"] for r in rows}
    except Exception as e:
        logging.warning(f"Посевы {bracket_id} не прочитались: {e}")
        return {}


async def bracket_next_round(bracket_id: int, winners: list,
                             round_minutes: int = 10) -> bool:
    """Поставить следующий круг и открыть ему новое окно."""
    pool = await get_pool()
    if not pool:
        return False
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                round_no = await conn.fetchval(
                    f"SELECT round_no + 1 FROM {SCHEMA}.draw_brackets "
                    f"WHERE id = $1", bracket_id)
                for position, user_id in enumerate(winners):
                    await conn.execute(
                        f"""INSERT INTO {SCHEMA}.draw_bracket_slots
                            (bracket_id, round_no, slot, user_id)
                            VALUES ($1, $2, $3, $4)
                            ON CONFLICT (bracket_id, round_no, slot)
                            DO UPDATE SET user_id = EXCLUDED.user_id""",
                        bracket_id, round_no, position, user_id)
                await conn.execute(
                    f"""UPDATE {SCHEMA}.draw_brackets SET
                        round_no = $2,
                        set_no = 1,
                        round_opened_at = NOW(),
                        round_closes_at = NOW() + ($3 || ' minutes')::interval
                        WHERE id = $1""",
                    bracket_id, round_no, str(int(round_minutes)))
        return True
    except Exception as e:
        logging.error(f"Следующий круг {bracket_id} не поставился: {e}")
        return False


async def bracket_set_record(bracket_id: int, round_no: int, set_no: int,
                             scores: dict, winners: set) -> None:
    """Записать итог сета: у кого какой счёт и кто его взял."""
    pool = await get_pool()
    if not pool:
        return
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                for user_id, score in scores.items():
                    await conn.execute(
                        f"""INSERT INTO {SCHEMA}.draw_bracket_sets
                            (bracket_id, round_no, set_no, user_id, score, won)
                            VALUES ($1, $2, $3, $4, $5, $6)
                            ON CONFLICT (bracket_id, round_no, set_no, user_id)
                            DO UPDATE SET score = EXCLUDED.score,
                                          won = EXCLUDED.won""",
                        bracket_id, int(round_no), int(set_no), user_id,
                        score, user_id in winners)
    except Exception as e:
        logging.error(f"Итог сета {set_no} не записался: {e}")


async def bracket_set_wins(bracket_id: int, round_no: int):
    """{участник: сколько сетов взял в этом круге}.

    В словаре только те, кто хотя бы раз играл: отсутствие означает
    неявку, и правила разбора отличают её от проигранных сетов.
    """
    pool = await get_pool()
    if not pool:
        return {}
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""SELECT user_id,
                           COUNT(*) FILTER (WHERE won) AS wins
                    FROM {SCHEMA}.draw_bracket_sets
                    WHERE bracket_id = $1 AND round_no = $2
                    GROUP BY user_id""",
                bracket_id, int(round_no))
        return {r["user_id"]: r["wins"] for r in rows}
    except Exception as e:
        logging.warning(f"Счёт по сетам не собрался: {e}")
        return {}


async def bracket_round_totals_all_sets(bracket_id: int, round_no: int):
    """{участник: сумма очков за все сыгранные сеты круга} — тайбрейк."""
    pool = await get_pool()
    if not pool:
        return {}
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""SELECT user_id, COALESCE(SUM(score), 0) AS total
                    FROM {SCHEMA}.draw_bracket_sets
                    WHERE bracket_id = $1 AND round_no = $2
                    GROUP BY user_id""",
                bracket_id, int(round_no))
        return {r["user_id"]: r["total"] for r in rows}
    except Exception as e:
        logging.warning(f"Суммы по сетам не собрались: {e}")
        return {}


async def bracket_next_set(bracket_id: int, set_minutes: int) -> bool:
    """Открыть следующий сет того же круга."""
    pool = await get_pool()
    if not pool:
        return False
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                f"""UPDATE {SCHEMA}.draw_brackets SET
                    set_no = set_no + 1,
                    round_opened_at = NOW(),
                    round_closes_at = NOW() + ($2 || ' minutes')::interval
                    WHERE id = $1""",
                bracket_id, str(int(set_minutes)))
        return True
    except Exception as e:
        logging.error(f"Следующий сет {bracket_id} не открылся: {e}")
        return False


async def bracket_finish(bracket_id: int) -> None:
    pool = await get_pool()
    if not pool:
        return
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                f"UPDATE {SCHEMA}.draw_brackets SET status = 'done' "
                f"WHERE id = $1", bracket_id)
    except Exception as e:
        logging.warning(f"Сетка {bracket_id} не закрылась: {e}")


async def brackets_due():
    """Сетки, у которых вышло время круга. Без них один неявившийся
    останавливал бы весь вечер."""
    pool = await get_pool()
    if not pool:
        return []
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT * FROM {SCHEMA}.draw_brackets "
                f"WHERE status = 'running' AND NOW() >= round_closes_at")
        return [dict(r) for r in rows]
    except Exception as e:
        logging.warning(f"Список сеток не пришёл: {e}")
        return []


# ---------------------------------------------------------------------
# История личных встреч
# ---------------------------------------------------------------------


async def h2h_record(match_id: str, player_a: str, player_b: str,
                     winner: str, score: str = None, tournament: str = None,
                     surface: str = None, tour: str = None,
                     played_on=None) -> bool:
    """Записать сыгранный матч в историю пары. Повторно — не перезаписываем.

    Итоги выходят каждое утро и могут пройти по вчерашнему дню дважды.
    История, которая меняется от повторного прохода, историей не
    является.
    """
    pool = await get_pool()
    if not pool:
        return False
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                f"""INSERT INTO {SCHEMA}.h2h_matches
                    (match_id, player_a, player_b, winner, score,
                     tournament, surface, tour, played_on)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                    ON CONFLICT (match_id) DO UPDATE SET
                        surface = COALESCE({SCHEMA}.h2h_matches.surface,
                                           EXCLUDED.surface)""",
                match_id, player_a, player_b, winner, score, tournament,
                surface, tour, played_on)
        return True
    except Exception as e:
        logging.warning(f"Встреча {match_id} не записалась: {e}")
        return False


async def h2h_pair(player_a: str, player_b: str, limit: int = 20):
    """Все известные встречи этой пары, от свежих к старым."""
    pool = await get_pool()
    if not pool:
        return []
    first, second = sorted([player_a, player_b])
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""SELECT winner, score, tournament, surface, played_on
                    FROM {SCHEMA}.h2h_matches
                    WHERE player_a = $1 AND player_b = $2
                    ORDER BY played_on DESC NULLS LAST, recorded_at DESC
                    LIMIT $3""",
                first, second, limit)
        return [dict(r) for r in rows]
    except Exception as e:
        logging.warning(f"История пары не прочиталась: {e}")
        return []


async def h2h_fill_surface(tournament: str, surface: str) -> int:
    """Проставить покрытие всем записям турнира, где его не было.

    Владелица отвечает на запрос уже после того, как матчи сыграны, —
    без этого её ответ достался бы только будущим встречам.
    """
    pool = await get_pool()
    if not pool:
        return 0
    try:
        async with pool.acquire() as conn:
            status = await conn.execute(
                f"UPDATE {SCHEMA}.h2h_matches SET surface = $2 "
                f"WHERE LOWER(tournament) = $1 AND surface IS NULL",
                (tournament or "").strip().lower(), surface)
        return int(status.rsplit(" ", 1)[-1]) if status else 0
    except Exception as e:
        logging.warning(f"Покрытие в истории не проставилось: {e}")
        return 0


# ---------------------------------------------------------------------
# Покрытие турнира
# ---------------------------------------------------------------------


async def surface_override(name: str):
    """Поправка владелицы для этого турнира или None."""
    pool = await get_pool()
    if not pool:
        return None
    try:
        async with pool.acquire() as conn:
            return await conn.fetchval(
                f"SELECT surface FROM {SCHEMA}.tournament_surface "
                f"WHERE name = $1", (name or "").strip().lower())
    except Exception as e:
        logging.warning(f"Поправка покрытия не прочиталась: {e}")
        return None


async def tournament_is_exhibition(name: str) -> bool:
    """Помечен ли турнир владелицей как показательный."""
    pool = await get_pool()
    if not pool:
        return False
    try:
        async with pool.acquire() as conn:
            return bool(await conn.fetchval(
                f"SELECT exhibition FROM {SCHEMA}.tournament_surface "
                f"WHERE name = $1", (name or "").strip().lower()))
    except Exception as e:
        logging.warning(f"Пометка о показательном не прочиталась: {e}")
        return False


async def tournament_mark_exhibition(name: str, tour: str = None) -> int:
    """Пометить турнир показательным и ВЫЧИСТИТЬ его из истории встреч.

    Пометка задним числом: матчи могли записаться до того, как мы
    узнали, что турнир показательный. Оставить их значит хранить
    искажённый счёт пары — и не знать об этом.
    """
    pool = await get_pool()
    if not pool:
        return 0
    key = (name or "").strip().lower()
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    f"""INSERT INTO {SCHEMA}.tournament_surface
                        (name, tour, surface, exhibition)
                        VALUES ($1, $2, NULL, TRUE)
                        ON CONFLICT (name) DO UPDATE SET
                            exhibition = TRUE, tour = EXCLUDED.tour,
                            set_at = NOW()""",
                    key, tour)
                status = await conn.execute(
                    f"DELETE FROM {SCHEMA}.h2h_matches "
                    f"WHERE LOWER(tournament) = $1", key)
                await conn.execute(
                    f"DELETE FROM {SCHEMA}.surface_unknown WHERE name = $1", key)
        return int(status.rsplit(" ", 1)[-1]) if status else 0
    except Exception as e:
        logging.error(f"Турнир {name} не помечен показательным: {e}")
        return 0


async def surface_set(name: str, surface: str, tour: str = None) -> bool:
    pool = await get_pool()
    if not pool:
        return False
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    f"""INSERT INTO {SCHEMA}.tournament_surface
                        (name, tour, surface) VALUES ($1, $2, $3)
                        ON CONFLICT (name) DO UPDATE SET
                            surface = EXCLUDED.surface, tour = EXCLUDED.tour,
                            set_at = NOW()""",
                    (name or "").strip().lower(), tour, surface)
                await conn.execute(
                    f"DELETE FROM {SCHEMA}.surface_unknown WHERE name = $1",
                    (name or "").strip().lower())
        return True
    except Exception as e:
        logging.error(f"Покрытие {name} не сохранилось: {e}")
        return False


async def surface_note_unknown(name: str, tour: str = None) -> None:
    """Запомнить турнир, покрытия которого мы не знаем."""
    if not (name or "").strip():
        return
    pool = await get_pool()
    if not pool:
        return
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                f"INSERT INTO {SCHEMA}.surface_unknown (name, tour) "
                f"VALUES ($1, $2) ON CONFLICT (name) DO NOTHING",
                (name or "").strip().lower(), tour)
    except Exception as e:
        logging.warning(f"Неизвестное покрытие не записалось: {e}")


async def surfaces_unknown(limit: int = 20):
    """[(название, тур)] — чего мы не знаем, в порядке появления."""
    pool = await get_pool()
    if not pool:
        return []
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT name, tour FROM {SCHEMA}.surface_unknown "
                f"ORDER BY seen_at LIMIT $1", limit)
        return [(r["name"], r["tour"]) for r in rows]
    except Exception as e:
        logging.warning(f"Список неизвестных покрытий не пришёл: {e}")
        return []


async def remember_match(match_id: str, tour: str, title: str,
                         starts_at) -> None:
    """Запомнить матч и время его начала — при публикации расписания.

    Исход не трогаем: он приходит позже, и повторная публикация
    расписания не должна его стирать.
    """
    pool = await get_pool()
    if not pool:
        return
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                f"""INSERT INTO {SCHEMA}.match_facts
                    (match_id, tour, title, starts_at)
                    VALUES ($1, $2, $3, $4)
                    ON CONFLICT (match_id) DO UPDATE SET
                        tour = EXCLUDED.tour, title = EXCLUDED.title,
                        starts_at = COALESCE(EXCLUDED.starts_at,
                                             {SCHEMA}.match_facts.starts_at)""",
                match_id, tour, title, starts_at)
    except Exception as e:
        logging.warning(f"Матч {match_id} не запомнился: {e}")


async def record_winner(match_id: str, winner_side: int) -> None:
    """Записать исход — один раз, в минуту, когда он виден.

    Переписывать уже записанное не даём: итоги выходят каждое утро, и
    повторный проход по вчерашнему дню не должен менять историю, на
    которой считаются серии.
    """
    pool = await get_pool()
    if not pool:
        return
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                f"""INSERT INTO {SCHEMA}.match_facts
                    (match_id, winner_side, decided_at)
                    VALUES ($1, $2, NOW())
                    ON CONFLICT (match_id) DO UPDATE SET
                        winner_side = COALESCE({SCHEMA}.match_facts.winner_side,
                                               EXCLUDED.winner_side),
                        decided_at = COALESCE({SCHEMA}.match_facts.decided_at,
                                              EXCLUDED.decided_at)""",
                match_id, int(winner_side))
    except Exception as e:
        logging.warning(f"Исход {match_id} не записался: {e}")


async def match_fact(match_id: str):
    """Что мы знаем о матче: время начала и исход. None — не знаем ничего."""
    pool = await get_pool()
    if not pool:
        return None
    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT match_id, tour, title, starts_at, winner_side, "
                f"decided_at FROM {SCHEMA}.match_facts WHERE match_id = $1",
                match_id)
        return dict(row) if row else None
    except Exception as e:
        logging.warning(f"Факты о матче {match_id} не прочитались: {e}")
        return None


async def save_pick(match_id: str, user_id: int, side: int):
    """Прогноз читателя. Передумал — засчитываем последний ответ.

    Возвращает (голоса за первого, голоса за второго) либо None, если
    записать не вышло: молча «сохранено» говорить нельзя.

    ОТМЕТКА «ДО НАЧАЛА». Голос, поставленный после первого мяча, в
    конкурсе не считается — иначе можно дождаться результата и поставить
    галочку на победителя. Голосовать при этом никто не мешает: в канале
    по старым постам голосуют, и так задумано. Переставленный после
    начала голос отметку теряет — то есть выбывает из зачёта, а не
    подменяет собой прежний.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            # Время начала знаем из расписания. Не знаем — считаем, что
            # прогноз честный: наказывать за наш же пробел нельзя.
            before = await conn.fetchval(
                f"SELECT starts_at IS NULL OR NOW() < starts_at "
                f"FROM {SCHEMA}.match_facts WHERE match_id = $1", match_id)
            if before is None:
                before = True
            await conn.execute(
                f"INSERT INTO {SCHEMA}.match_picks "
                f"(user_id, match_id, side, before_start) "
                "VALUES ($1, $2, $3, $4) "
                "ON CONFLICT (user_id, match_id) DO UPDATE SET "
                "side = $3, before_start = $4",
                user_id, match_id, int(side), bool(before))
            row = await conn.fetchrow(
                f"SELECT COUNT(*) FILTER (WHERE side = 0) AS a, "
                f"COUNT(*) FILTER (WHERE side = 1) AS b "
                f"FROM {SCHEMA}.match_picks WHERE match_id = $1", match_id)
        return (row["a"], row["b"]) if row else (0, 0)
    except Exception as e:
        logging.error(f"Прогноз не сохранился: {e}")
        return None


async def remember_card(user_id: int, match_id: str, message_id: int) -> None:
    """Запомнить личную карточку матча, чтобы потом обновить в ней доли."""
    pool = await get_pool()
    if not pool:
        return
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                f"UPDATE {SCHEMA}.match_alerts SET card_message_id = $1 "
                f"WHERE user_id = $2 AND match_id = $3",
                message_id, user_id, match_id)
    except Exception as e:
        logging.warning(f"Карточка {user_id}/{match_id} не запомнилась: {e}")


async def alert_row(user_id: int, match_id: str):
    """Запись о подписке — название и время начала для пересборки карточки."""
    pool = await get_pool()
    if not pool:
        return None
    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT title, starts_at, tour FROM {SCHEMA}.match_alerts "
                f"WHERE user_id = $1 AND match_id = $2", user_id, match_id)
        return dict(row) if row else None
    except Exception as e:
        logging.warning(f"Подписка {user_id}/{match_id} не прочиталась: {e}")
        return None


async def alerts_drop_nonhuman() -> int:
    """Убрать подписки, заведённые не на человека.

    Отрицательный номер — это чат: личное напоминание по нему уехало бы
    в канал. Такие записи могли лечь до того, как появилась проверка.
    """
    pool = await get_pool()
    if not pool:
        return 0
    try:
        async with pool.acquire() as conn:
            status = await conn.execute(
                f"DELETE FROM {SCHEMA}.match_alerts "
                f"WHERE user_id <= 0 OR user_id IN (136817688, 1087968824)")
        return int(status.rsplit(" ", 1)[-1]) if status else 0
    except Exception as e:
        logging.warning(f"Чужие подписки не убрались: {e}")
        return 0


async def alerts_of_user(user_id: int):
    """На какие матчи человек подписан и они ещё не закончились.

    Нужно, чтобы не спрашивать «какой матч смотрим» у того, кто уже
    выбрал: он выбрал, когда жал колокольчик.
    """
    pool = await get_pool()
    if not pool:
        return []
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""SELECT match_id, tour, title, starts_at
                    FROM {SCHEMA}.match_alerts
                    WHERE user_id = $1 AND NOT result_sent
                    ORDER BY starts_at NULLS LAST""",
                user_id)
        return [dict(r) for r in rows]
    except Exception as e:
        logging.warning(f"Подписки {user_id} не прочитались: {e}")
        return []


async def card_message(user_id: int, match_id: str):
    """Номер уже присланной карточки матча или None.

    Нужен, чтобы не прислать её второй раз: по ссылке из канала человек
    попадает в бота тем же путём, каким оформляется подписка, и без
    этой проверки получал бы две одинаковые карточки подряд.
    """
    pool = await get_pool()
    if not pool:
        return None
    try:
        async with pool.acquire() as conn:
            return await conn.fetchval(
                f"SELECT card_message_id FROM {SCHEMA}.match_alerts "
                f"WHERE user_id = $1 AND match_id = $2", user_id, match_id)
    except Exception as e:
        logging.warning(f"Карточка {user_id}/{match_id} не прочиталась: {e}")
        return None


async def match_cards(match_id: str):
    """[(user_id, message_id, tour)] — личные карточки этого матча.

    Тур возвращается вместе с ними: кнопка «выключить напоминание»
    собирается из него, а в обработчике голоса тура нет — там только
    номер матча.
    """
    pool = await get_pool()
    if not pool:
        return []
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT user_id, card_message_id, tour "
                f"FROM {SCHEMA}.match_alerts "
                f"WHERE match_id = $1 AND card_message_id IS NOT NULL",
                match_id)
        return [(r["user_id"], r["card_message_id"], r["tour"]) for r in rows]
    except Exception as e:
        logging.warning(f"Карточки матча {match_id} не прочитались: {e}")
        return []


# ---------------------------------------------------------------------
# Личные встречи
# ---------------------------------------------------------------------


async def h2h_get(match_id: str):
    """Заполненная статистика или None"""
    pool = await get_pool()
    if not pool:
        return None
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"SELECT match_id, tour, title, meetings, wins_first, surfaces, "
            f"years, note, published FROM {SCHEMA}.match_h2h WHERE match_id = $1",
            match_id)
    return dict(row) if row else None


async def h2h_filled_pairs():
    """Пары, по которым владелица уже всё внесла. Их не переспрашиваем."""
    pool = await get_pool()
    if not pool:
        return set()
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT DISTINCT pair_key FROM {SCHEMA}.match_h2h "
                f"WHERE pair_key IS NOT NULL")
        return {r["pair_key"] for r in rows}
    except Exception as e:
        logging.warning(f"Заполненные пары не прочитались: {e}")
        return set()


async def h2h_save(match_id: str, tour: str, title: str, meetings: int,
                   wins_first: int, surfaces: str, years: str,
                   note: str = None, pair_key: str = None) -> bool:
    """Сохранить присланное. Повторное заполнение переписывает старое и
    снимает отметку о публикации: исправили — значит, публиковать заново."""
    pool = await get_pool()
    if not pool:
        return False
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                f"""INSERT INTO {SCHEMA}.match_h2h
                    (match_id, tour, title, meetings, wins_first, surfaces,
                     years, note, pair_key, published, filled_at)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, FALSE, NOW())
                    ON CONFLICT (match_id) DO UPDATE SET
                        tour = EXCLUDED.tour, title = EXCLUDED.title,
                        meetings = EXCLUDED.meetings,
                        wins_first = EXCLUDED.wins_first,
                        surfaces = EXCLUDED.surfaces, years = EXCLUDED.years,
                        note = EXCLUDED.note, pair_key = EXCLUDED.pair_key,
                        published = FALSE, filled_at = NOW()""",
                match_id, tour, title, meetings, wins_first, surfaces, years,
                note, pair_key)
        return True
    except Exception as e:
        logging.error(f"Личные встречи {match_id} не сохранились: {e}")
        return False


async def h2h_mark_published(match_id: str) -> None:
    pool = await get_pool()
    if not pool:
        return
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                f"UPDATE {SCHEMA}.match_h2h SET published = TRUE WHERE match_id = $1",
                match_id)
    except Exception as e:
        logging.warning(f"Отметка о публикации {match_id} не легла: {e}")


async def pick_of(user_id: int, match_id: str):
    """За кого проголосовал этот человек. None — ещё не голосовал.

    От этого зависит, что он видит: до своего голоса процентов на
    кнопках нет вовсе, иначе они читаются как «я уже нажимал».
    """
    pool = await get_pool()
    if not pool:
        return None
    try:
        async with pool.acquire() as conn:
            return await conn.fetchval(
                f"SELECT side FROM {SCHEMA}.match_picks "
                f"WHERE user_id = $1 AND match_id = $2", user_id, match_id)
    except Exception as e:
        logging.warning(f"Голос {user_id}/{match_id} не прочитался: {e}")
        return None


async def pick_counts(match_id: str):
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT COUNT(*) FILTER (WHERE side = 0) AS a, "
                f"COUNT(*) FILTER (WHERE side = 1) AS b "
                f"FROM {SCHEMA}.match_picks WHERE match_id = $1", match_id)
        return (row["a"], row["b"]) if row else (0, 0)
    except Exception as e:
        logging.error(f"Прогнозы недоступны: {e}")
        return 0, 0


async def my_alerts(user_id: int) -> int:
    """Сколько матчей человек ждёт. Для личного экрана — одна цифра."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetchval(
                f"SELECT COUNT(*) FROM {SCHEMA}.match_alerts "
                "WHERE user_id = $1 AND NOT sent", user_id) or 0
    except Exception as e:
        logging.error(f"Счёт напоминаний недоступен: {e}")
        return 0


async def alert_subscribers(match_id: str):
    """[(user_id, title, tour)] тех, кому ещё предстоит напомнить о матче"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT user_id, title, tour FROM {SCHEMA}.match_alerts "
                "WHERE match_id = $1 AND NOT sent", match_id)
        return [(r["user_id"], r["title"], r["tour"]) for r in rows]
    except Exception as e:
        logging.error(f"Подписчики матча недоступны: {e}")
        return []


async def close_alerts(match_id: str) -> int:
    """Закрыть напоминания о матче — он отменён либо уже не состоится"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            done = await conn.execute(
                f"UPDATE {SCHEMA}.match_alerts SET sent = TRUE "
                "WHERE match_id = $1 AND NOT sent", match_id)
        return int(done.rsplit(" ", 1)[-1]) if done else 0
    except Exception as e:
        logging.error(f"Напоминания не закрыты: {e}")
        return 0


async def update_alert_time(match_id: str, starts_at) -> int:
    """Новое время начала для всех подписок на матч. Возвращает число строк."""
    if starts_at is not None and starts_at.tzinfo is not None:
        starts_at = starts_at.astimezone(timezone.utc).replace(tzinfo=None)
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            done = await conn.execute(
                f"UPDATE {SCHEMA}.match_alerts SET starts_at = $1 "
                "WHERE match_id = $2 AND NOT sent AND starts_at IS DISTINCT FROM $1",
                starts_at, match_id)
        return int(done.rsplit(" ", 1)[-1]) if done else 0
    except Exception as e:
        logging.error(f"Время матча не обновилось: {e}")
        return 0


async def due_alerts(within_minutes: int = 10):
    """Напоминания, которым пора уйти: матч вот-вот начнётся"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""SELECT user_id, match_id, tour, title FROM {SCHEMA}.match_alerts
                    WHERE NOT sent AND starts_at IS NOT NULL
                      AND starts_at <= NOW() + ($1 || ' minutes')::interval
                      AND starts_at > NOW() - interval '3 hours'""",
                str(within_minutes))
        return [tuple(r) for r in rows]
    except Exception as e:
        logging.error(f"Напоминания недоступны: {e}")
        return []


async def alerts_overview(limit: int = 12):
    """Последние напоминания и часы самой базы — для разбора поломок.

    Часы важны не меньше записей: starts_at хранится в UTC, а выбирается
    сравнением с NOW() базы. Если база живёт не по UTC, записи есть, а
    рассылка молчит — и понять это можно только увидев оба времени.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""SELECT user_id, match_id, tour, title, starts_at, sent
                    FROM {SCHEMA}.match_alerts
                    ORDER BY created_at DESC LIMIT $1""", limit)
            now = await conn.fetchval("SELECT NOW()")
            waiting = await conn.fetchval(
                f"SELECT COUNT(*) FROM {SCHEMA}.match_alerts WHERE NOT sent")
        return [dict(r) for r in rows], now, waiting
    except Exception as e:
        logging.error(f"Обзор напоминаний недоступен: {e}")
        note_error("обзор напоминаний", e)
        return [], None, 0


async def awaiting_result(hours: int = 12):
    """Кому обещали матч, который уже должен был закончиться.

    Берём тех, кому напоминание ушло: человек, не получивший начала, не
    ждёт и конца. Окно в часы — чтобы не тащить всю историю: матч,
    начавшийся вчера, свой результат уже не новость.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""SELECT user_id, match_id, tour, title FROM {SCHEMA}.match_alerts
                    WHERE sent AND NOT result_sent AND starts_at IS NOT NULL
                      AND starts_at < NOW() - interval '40 minutes'
                      AND starts_at > NOW() - ($1 || ' hours')::interval""",
                str(hours))
        return [tuple(r) for r in rows]
    except Exception as e:
        logging.error(f"Ожидающие результата недоступны: {e}")
        return []


async def mark_result_sent(user_id: int, match_id: str) -> bool:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"UPDATE {SCHEMA}.match_alerts SET result_sent = TRUE "
                "WHERE user_id = $1 AND match_id = $2", user_id, match_id)
        return True
    except Exception as e:
        logging.error(f"Отметка об итоге не сохранена: {e}")
        return False


async def mark_alert_sent(user_id: int, match_id: str) -> bool:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"UPDATE {SCHEMA}.match_alerts SET sent = TRUE "
                "WHERE user_id = $1 AND match_id = $2", user_id, match_id)
        return True
    except Exception as e:
        logging.error(f"Отметка о доставке не сохранена: {e}")
        return False


async def check_subscription(user_id: int) -> bool:
    """Проверяет, активна ли платная подписка. При недоступной БД считаем, что подписки нет."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(f"SELECT expires_at FROM {SCHEMA}.subscriptions WHERE user_id = $1", user_id)
    except Exception as e:
        logging.error(f"БД недоступна при проверке подписки: {e}")
        return False

    if not row or not row["expires_at"]:
        return False
    try:
        expires_at = datetime.fromisoformat(row["expires_at"])
        return expires_at > datetime.now()
    except ValueError:
        return False

async def add_or_extend_subscription(user_id: int, days: int):
    """Создает или продлевает платную подписку на N дней"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(f"SELECT expires_at FROM {SCHEMA}.subscriptions WHERE user_id = $1", user_id)

        now = datetime.now()
        if row and row["expires_at"]:
            try:
                current_expires = datetime.fromisoformat(row["expires_at"])
                start_date = current_expires if current_expires > now else now
            except ValueError:
                start_date = now
        else:
            start_date = now

        new_expires = start_date + timedelta(days=days)
        await conn.execute(
            f"INSERT INTO {SCHEMA}.subscriptions (user_id, expires_at) VALUES ($1, $2) "
            "ON CONFLICT (user_id) DO UPDATE SET expires_at = EXCLUDED.expires_at",
            user_id, new_expires.isoformat()
        )


# --- ФУНКЦИИ ДЛЯ РАБОТЫ С ЛИМИТАМИ ИИ ---

async def get_ai_requests_count(user_id: int) -> int:
    """Получает количество запросов пользователя к Claude за сегодня"""
    today = datetime.now().date().isoformat()
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT requests_count, last_request_date FROM {SCHEMA}.ai_limits WHERE user_id = $1", user_id
            )
    except Exception as e:
        logging.error(f"БД недоступна при чтении лимитов ИИ: {e}")
        return 0

    if row and row["last_request_date"] == today:
        return row["requests_count"]
    return 0

async def increment_ai_requests(user_id: int):
    """Увеличивает счетчик запросов к Claude на 1"""
    today = datetime.now().date().isoformat()
    current_count = await get_ai_requests_count(user_id)
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"INSERT INTO {SCHEMA}.ai_limits (user_id, requests_count, last_request_date) VALUES ($1, $2, $3) "
                "ON CONFLICT (user_id) DO UPDATE SET requests_count = EXCLUDED.requests_count, "
                "last_request_date = EXCLUDED.last_request_date",
                user_id, current_count + 1, today
            )
    except Exception as e:
        logging.error(f"БД недоступна при записи лимитов ИИ: {e}")


# --- ЛОГИРОВАНИЕ ПРОДУКТОВОЙ АНАЛИТИКИ ---

async def log_action(user_id: int, section: str, lang: str):
    """Фиксирует клик пользователя для подсчета DAU/MAU и долей трафика"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"INSERT INTO {SCHEMA}.user_logs (user_id, section, lang) VALUES ($1, $2, $3)",
                user_id, section, lang
            )
    except Exception as e:
        logging.error(f"Ошибка логирования продуктовой аналитики: {e}")

async def get_metrics_summary():
    """Возвращает (dau, mau, total_clicks, sections_data, langs_data) для дашборда аналитики"""
    dau, mau, total_clicks = 0, 0, 0
    sections_data, langs_data = {}, {}
    pool = await get_pool()
    async with pool.acquire() as conn:
        dau = await conn.fetchval(
            f"SELECT COUNT(DISTINCT user_id) FROM {SCHEMA}.user_logs WHERE timestamp >= NOW() - INTERVAL '1 day'"
        ) or 0
        mau = await conn.fetchval(
            f"SELECT COUNT(DISTINCT user_id) FROM {SCHEMA}.user_logs WHERE timestamp >= NOW() - INTERVAL '30 days'"
        ) or 0
        total_clicks = await conn.fetchval(f"SELECT COUNT(*) FROM {SCHEMA}.user_logs") or 0

        if total_clicks > 0:
            rows = await conn.fetch(f"SELECT section, COUNT(*) as cnt FROM {SCHEMA}.user_logs GROUP BY section")
            for r in rows:
                sections_data[r["section"]] = r["cnt"]
            rows = await conn.fetch(f"SELECT lang, COUNT(*) as cnt FROM {SCHEMA}.user_logs GROUP BY lang")
            for r in rows:
                langs_data[r["lang"]] = r["cnt"]

    return dau, mau, total_clicks, sections_data, langs_data


# --- ФУНКЦИИ ДЛЯ ЕЖЕДНЕВНЫХ НОВОСТЕЙ ---

async def save_daily_news(country: str, content: str):
    """Сохраняет свежую подборку заголовков по стране (перезаписывает предыдущую)"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            f"INSERT INTO {SCHEMA}.daily_news (country, content, fetched_at) VALUES ($1, $2, $3) "
            "ON CONFLICT (country) DO UPDATE SET content = EXCLUDED.content, fetched_at = EXCLUDED.fetched_at",
            country, content, datetime.now().isoformat()
        )

async def get_daily_news(country: str):
    """Возвращает (content, fetched_at) для страны или (None, None), если новостей ещё нет"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(f"SELECT content, fetched_at FROM {SCHEMA}.daily_news WHERE country = $1", country)
        return (row["content"], row["fetched_at"]) if row else (None, None)
    except Exception as e:
        logging.error(f"БД недоступна при чтении новостей: {e}")
        return (None, None)


# --- ФУНКЦИИ ДЛЯ ПОИСКА ПАРТНЁРА ПО ИГРЕ (падел / настольный теннис) ---

async def add_game_partner(sport: str, city: str, level: str, available_time: str, username: str):
    """Сохраняет анкету игрока, ищущего партнёра"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            f"INSERT INTO {SCHEMA}.game_partners (sport, city, level, available_time, username) "
            "VALUES ($1, $2, $3, $4, $5)",
            sport, city, level, available_time, username
        )

async def get_game_partners(sport: str, limit: int = 50):
    """Возвращает список анкет по конкретному виду спорта, самые новые первыми"""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"SELECT city, level, available_time, username, created_at FROM {SCHEMA}.game_partners "
            "WHERE sport = $1 ORDER BY created_at DESC LIMIT $2",
            sport, limit
        )
        return [
            {
                "city": r["city"],
                "level": r["level"],
                "available_time": r["available_time"],
                "username": r["username"],
                "created_at": str(r["created_at"])
            }
            for r in rows
        ]


# --- ФУНКЦИИ ДЛЯ РЕЦЕПТОВ (блок кулинарии) ---

async def add_recipe(category: str, title: str, text_content: str, video_file_id: str,
                     link_url: str, photo_file_id: str = None, source_key: str = None) -> str:
    """Сохраняет рецепт. Возвращает 'added', 'duplicate' или 'error'.

    source_key — отпечаток исходного поста, чтобы повторная пересылка того же
    рецепта не плодила дубли.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            if source_key:
                inserted = await conn.fetchval(
                    f"INSERT INTO {SCHEMA}.recipes "
                    "(category, title, text_content, video_file_id, link_url, photo_file_id, source_key) "
                    "VALUES ($1, $2, $3, $4, $5, $6, $7) "
                    "ON CONFLICT (source_key) DO NOTHING RETURNING id",
                    category, title, text_content, video_file_id, link_url,
                    photo_file_id, source_key
                )
                return "added" if inserted else "duplicate"

            await conn.execute(
                f"INSERT INTO {SCHEMA}.recipes "
                "(category, title, text_content, video_file_id, link_url, photo_file_id) "
                "VALUES ($1, $2, $3, $4, $5, $6)",
                category, title, text_content, video_file_id, link_url, photo_file_id
            )
            return "added"
    except Exception as e:
        # Точный текст возвращаем наверх, а не прячем за общим «ошибка базы»:
        # админ увидит причину сразу в чате, без похода в логи Render.
        logging.error(f"Не удалось сохранить рецепт: {type(e).__name__}: {e}")
        return f"error:{type(e).__name__}: {e}"


async def count_recipes(category: str = None) -> int:
    """Сколько рецептов в банке — всего или в одной категории"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            if category:
                return await conn.fetchval(
                    f"SELECT COUNT(*) FROM {SCHEMA}.recipes WHERE category = $1", category
                ) or 0
            return await conn.fetchval(f"SELECT COUNT(*) FROM {SCHEMA}.recipes") or 0
    except Exception as e:
        logging.error(f"БД недоступна при подсчёте рецептов: {e}")
        return 0

async def get_recipe_titles(category: str, limit: int = 15, offset: int = 0):
    """Страница списка рецептов: (id, title), отсортированные по названию.

    lower() нужен, чтобы «Борщ» и «борщ» стояли рядом, а не двумя группами.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT id, title FROM {SCHEMA}.recipes "
                "WHERE category = $1 ORDER BY lower(title), id LIMIT $2 OFFSET $3",
                category, limit, offset
            )
        return [(r["id"], r["title"]) for r in rows]
    except Exception as e:
        logging.error(f"БД недоступна при чтении списка рецептов: {e}")
        return []

async def get_recipe_by_id(recipe_id: int):
    """Возвращает (text_content, video_file_id, link_url, photo_file_id) рецепта по id"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT text_content, video_file_id, link_url, photo_file_id "
                f"FROM {SCHEMA}.recipes WHERE id = $1",
                recipe_id
            )
        if not row:
            return None
        return (row["text_content"], row["video_file_id"], row["link_url"], row["photo_file_id"])
    except Exception as e:
        logging.error(f"БД недоступна при чтении рецепта: {e}")
        return None


# --- КЭШ ПЕРЕВОДОВ ---

async def get_translations(source: str, ids: list, field: str, lang: str) -> dict:
    """{id: перевод} для тех записей, что уже переводились"""
    if not ids:
        return {}
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT source_id, text FROM {SCHEMA}.translations "
                "WHERE source = $1 AND field = $2 AND lang = $3 AND source_id = ANY($4::int[])",
                source, field, lang, ids
            )
        return {r["source_id"]: r["text"] for r in rows}
    except Exception as e:
        logging.error(f"БД недоступна при чтении переводов: {e}")
        return {}


async def save_translation(source: str, source_id: int, field: str, lang: str, text: str):
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"INSERT INTO {SCHEMA}.translations (source, source_id, field, lang, text) "
                "VALUES ($1, $2, $3, $4, $5) "
                "ON CONFLICT (source, source_id, field, lang) DO UPDATE SET text = EXCLUDED.text",
                source, source_id, field, lang, text
            )
    except Exception as e:
        logging.error(f"Не удалось сохранить перевод: {type(e).__name__}: {e}")


# --- ПУТЕШЕСТВИЯ: СТРАНА → ЛОКАЦИЯ → ПУБЛИКАЦИЯ ---

async def add_travel_place(country_ru, country_en, place, text_content,
                           photo_file_id, video_file_id, link_url, source_key) -> str:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            inserted = await conn.fetchval(
                f"INSERT INTO {SCHEMA}.travel_places "
                "(country_ru, country_en, place, text_content, photo_file_id, "
                "video_file_id, link_url, source_key) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7, $8) "
                "ON CONFLICT (source_key) DO NOTHING RETURNING id",
                country_ru, country_en, place, text_content,
                photo_file_id, video_file_id, link_url, source_key
            )
        return "added" if inserted else "duplicate"
    except Exception as e:
        logging.error(f"Не удалось сохранить локацию: {type(e).__name__}: {e}")
        return f"error:{type(e).__name__}: {e}"


async def add_spot(place_id: int, name: str, text: str, ordering: int,
                   address: str = None, url: str = None) -> str:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            got = await conn.fetchval(
                f"INSERT INTO {SCHEMA}.travel_spots "
                "(place_id, name, text_content, ordering, address, url) "
                "VALUES ($1, $2, $3, $4, $5, $6) "
                "ON CONFLICT (place_id, lower_name) DO NOTHING "
                "RETURNING id", place_id, name, text, ordering, address, url)
        return "added" if got else "duplicate"
    except Exception as e:
        logging.error(f"Достопримечательность не сохранена: {e}")
        return "error"


async def spots_of(place_id: int):
    """(id, название, текст, фото, был ли, номер поста) по порядку"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT id, name, text_content, photo_file_id, visited, channel_msg_id, "
                f"address, url FROM {SCHEMA}.travel_spots WHERE place_id = $1 "
                "ORDER BY ordering, id",
                place_id)
        return [tuple(r) for r in rows]
    except Exception as e:
        logging.error(f"Достопримечательности недоступны: {e}")
        return []


async def set_spot_visited(spot_id: int, visited: bool) -> bool:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"UPDATE {SCHEMA}.travel_spots SET visited = $1 WHERE id = $2",
                visited, spot_id)
        return True
    except Exception as e:
        logging.error(f"Отметка о посещении не сохранена: {e}")
        return False


async def toggle_vote(section: str, item_id: int, user_id: int):
    """Ставит или снимает голос. Возвращает (поставлен ли, сколько всего).

    Повторное нажатие снимает: кнопка-счётчик, которую нельзя отжать,
    превращается в ловушку для случайного касания.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            gone = await conn.execute(
                f"DELETE FROM {SCHEMA}.post_votes "
                "WHERE section = $1 AND item_id = $2 AND user_id = $3",
                section, item_id, user_id)
            added = not gone.endswith("1")
            if added:
                await conn.execute(
                    f"INSERT INTO {SCHEMA}.post_votes (section, item_id, user_id) "
                    "VALUES ($1, $2, $3) ON CONFLICT DO NOTHING",
                    section, item_id, user_id)
            total = await conn.fetchval(
                f"SELECT COUNT(*) FROM {SCHEMA}.post_votes "
                "WHERE section = $1 AND item_id = $2", section, item_id)
        return added, total
    except Exception as e:
        logging.error(f"Голос не учтён: {e}")
        return False, 0


async def vote_count(section: str, item_id: int) -> int:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetchval(
                f"SELECT COUNT(*) FROM {SCHEMA}.post_votes "
                "WHERE section = $1 AND item_id = $2", section, item_id) or 0
    except Exception as e:
        logging.error(f"Счётчик голосов недоступен: {e}")
        return 0


async def spots_without_photo(limit: int = 40):
    """(id, город, страна, название) мест без снимка — по маршруту"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT s.id, p.place, p.country_ru, s.name "
                f"FROM {SCHEMA}.travel_spots s "
                f"JOIN {SCHEMA}.travel_places p ON p.id = s.place_id "
                "WHERE s.photo_file_id IS NULL OR s.photo_file_id = '' "
                "ORDER BY p.country_ru, p.ordering, s.ordering LIMIT $1", limit)
        return [tuple(r) for r in rows]
    except Exception as e:
        logging.error(f"Места без фото недоступны: {e}")
        return []


async def set_spot_photo(spot_id: int, file_id: str) -> bool:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"UPDATE {SCHEMA}.travel_spots SET photo_file_id = $1 WHERE id = $2",
                file_id, spot_id)
        return True
    except Exception as e:
        logging.error(f"Фото места не сохранено: {e}")
        return False


async def spot_place(spot_id: int):
    """Город, которому принадлежит достопримечательность"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetchval(
                f"SELECT place_id FROM {SCHEMA}.travel_spots WHERE id = $1", spot_id)
    except Exception as e:
        logging.error(f"Город достопримечательности не найден: {e}")
        return None


async def spot_counts():
    """(всего, отмечено посещёнными, с фотографией)"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT COUNT(*) AS total, "
                f"COUNT(*) FILTER (WHERE visited) AS seen, "
                f"COUNT(*) FILTER (WHERE photo_file_id IS NOT NULL AND photo_file_id <> '') "
                f"AS shot FROM {SCHEMA}.travel_spots")
        return row["total"], row["seen"], row["shot"]
    except Exception as e:
        logging.error(f"Счётчики достопримечательностей недоступны: {e}")
        return 0, 0, 0


async def travel_all_ordered():
    """Все места маршрутом: (id, страна, место, текст, фото, номер поста)"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT id, country_ru, place, text_content, photo_file_id, "
                f"channel_msg_id FROM {SCHEMA}.travel_places "
                "ORDER BY country_ru, ordering, id")
        return [tuple(r) for r in rows]
    except Exception as e:
        logging.error(f"Список мест недоступен: {e}")
        return []


async def set_travel_msg(place_id: int, msg_id: int) -> bool:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"UPDATE {SCHEMA}.travel_places SET channel_msg_id = $1 WHERE id = $2",
                msg_id, place_id)
        return True
    except Exception as e:
        logging.error(f"Номер поста не сохранён: {e}")
        return False


async def travel_country_places(country_ru: str):
    """(id, место, номер поста) всех мест страны — для удаления целиком"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT id, place, channel_msg_id FROM {SCHEMA}.travel_places "
                "WHERE lower(country_ru) = lower($1) ORDER BY ordering, id", country_ru)
        return [(r["id"], r["place"], r["channel_msg_id"]) for r in rows]
    except Exception as e:
        logging.error(f"Места страны недоступны: {e}")
        return []


async def delete_travel_country(country_ru: str) -> int:
    """Удаляет все места страны. Возвращает, сколько удалено."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            done = await conn.execute(
                f"DELETE FROM {SCHEMA}.travel_places WHERE lower(country_ru) = lower($1)",
                country_ru)
        return int(done.rsplit(" ", 1)[-1]) if done else 0
    except Exception as e:
        logging.error(f"Страна не удалена: {e}")
        return 0


async def travel_by_msg(msg_id: int):
    """(id, место) по номеру поста — чтобы правку в канале отнести к месту"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT id, place FROM {SCHEMA}.travel_places WHERE channel_msg_id = $1",
                msg_id)
        return (row["id"], row["place"]) if row else None
    except Exception as e:
        logging.error(f"Место по номеру поста не найдено: {e}")
        return None


async def set_travel_order(source_key: str, ordering: int) -> bool:
    """Ставит место на его место в маршруте. Отдельно от вставки затем,
    что вставка существующее не трогает, а порядок поправить надо."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"UPDATE {SCHEMA}.travel_places SET ordering = $1 WHERE source_key = $2",
                ordering, source_key)
        return True
    except Exception as e:
        logging.error(f"Порядок места не сохранён: {e}")
        return False


async def travel_without_photo(limit: int = 40):
    """(id, страна, место) мест без фотографии — по ним и идёт дозагрузка"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT id, country_ru, place FROM {SCHEMA}.travel_places "
                "WHERE photo_file_id IS NULL OR photo_file_id = '' "
                "ORDER BY country_ru, ordering, place LIMIT $1", limit)
        return [(r["id"], r["country_ru"], r["place"]) for r in rows]
    except Exception as e:
        logging.error(f"Список мест без фото недоступен: {e}")
        return []


async def set_travel_photo(place_id: int, file_id: str) -> bool:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            done = await conn.execute(
                f"UPDATE {SCHEMA}.travel_places SET photo_file_id = $1 WHERE id = $2",
                file_id, place_id)
        return done.endswith("1")
    except Exception as e:
        logging.error(f"Фото места не сохранено: {e}")
        return False


async def set_travel_text(place_id: int, text: str) -> bool:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            done = await conn.execute(
                f"UPDATE {SCHEMA}.travel_places SET text_content = $1 WHERE id = $2",
                text, place_id)
        return done.endswith("1")
    except Exception as e:
        logging.error(f"Текст места не сохранён: {e}")
        return False


async def get_travel_countries():
    """Страны со счётчиком локаций, по алфавиту"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT country_ru, country_en, COUNT(*) AS n FROM {SCHEMA}.travel_places "
                "GROUP BY country_ru, country_en ORDER BY lower(country_ru)"
            )
        return [(r["country_ru"], r["country_en"], r["n"]) for r in rows]
    except Exception as e:
        logging.error(f"БД недоступна при чтении стран: {e}")
        return []


async def get_travel_places(country_ru: str):
    """Локации страны: (id, место)"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT id, place FROM {SCHEMA}.travel_places "
                "WHERE country_ru = $1 ORDER BY ordering, lower(place), id", country_ru
            )
        return [(r["id"], r["place"]) for r in rows]
    except Exception as e:
        logging.error(f"БД недоступна при чтении локаций: {e}")
        return []


async def get_travel_place(place_id: int):
    """(country_ru, place, text, photo, video, link)"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT country_ru, place, text_content, photo_file_id, video_file_id, "
                f"link_url FROM {SCHEMA}.travel_places WHERE id = $1", place_id
            )
        if not row:
            return None
        return (row["country_ru"], row["place"], row["text_content"],
                row["photo_file_id"], row["video_file_id"], row["link_url"])
    except Exception as e:
        logging.error(f"БД недоступна при чтении локации: {e}")
        return None


async def count_spots() -> int:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetchval(
                f"SELECT COUNT(*) FROM {SCHEMA}.travel_spots") or 0
    except Exception as e:
        logging.error(f"БД недоступна при подсчёте достопримечательностей: {e}")
        return 0


async def count_travel_places() -> int:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetchval(f"SELECT COUNT(*) FROM {SCHEMA}.travel_places") or 0
    except Exception as e:
        logging.error(f"БД недоступна при подсчёте локаций: {e}")
        return 0


async def update_travel_country(place_id: int, country_ru: str, country_en: str) -> bool:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"UPDATE {SCHEMA}.travel_places SET country_ru = $1, country_en = $2 "
                "WHERE id = $3", country_ru, country_en, place_id)
        return True
    except Exception as e:
        logging.error(f"Не удалось сменить страну: {type(e).__name__}: {e}")
        return False


# --- ПОСЕТИТЕЛИ ---

async def record_visitor(user_id: int, username, full_name, tg_language):
    """Отмечает визит: имя обновляем при каждом заходе, счётчик растёт.

    Имя и ник в Telegram меняются, поэтому храним последнее известное, а не
    первое: иначе через полгода список будет из устаревших подписей.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"""INSERT INTO {SCHEMA}.visitors
                    (user_id, username, full_name, tg_language, actions)
                    VALUES ($1, $2, $3, $4, 1)
                    ON CONFLICT (user_id) DO UPDATE SET
                        username = EXCLUDED.username,
                        full_name = EXCLUDED.full_name,
                        tg_language = EXCLUDED.tg_language,
                        last_seen = CURRENT_TIMESTAMP,
                        actions = visitors.actions + 1""",
                user_id, username, full_name, tg_language
            )
    except Exception as e:
        logging.error(f"Не удалось записать посетителя: {type(e).__name__}: {e}")


async def count_visitors() -> int:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetchval(f"SELECT COUNT(*) FROM {SCHEMA}.visitors") or 0
    except Exception as e:
        logging.error(f"БД недоступна при подсчёте посетителей: {e}")
        return 0


async def get_visitors(limit: int = 10, offset: int = 0):
    """Посетители, недавние первыми"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT user_id, username, full_name, tg_language, first_seen, "
                f"last_seen, actions FROM {SCHEMA}.visitors "
                "ORDER BY last_seen DESC LIMIT $1 OFFSET $2", limit, offset)
        return [dict(r) for r in rows]
    except Exception as e:
        logging.error(f"БД недоступна при чтении посетителей: {e}")
        return []


async def get_unnamed_visitors(limit: int = 50):
    """id тех, у кого имя не заполнено — они восстановлены из журнала кликов"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT user_id FROM {SCHEMA}.visitors "
                "WHERE full_name IS NULL OR full_name = '' "
                "ORDER BY last_seen DESC LIMIT $1", limit)
        return [r["user_id"] for r in rows]
    except Exception as e:
        logging.error(f"БД недоступна при чтении безымянных посетителей: {e}")
        return []


async def update_visitor_identity(user_id: int, username, full_name) -> bool:
    """Дописывает имя, не трогая счётчик действий и даты"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"UPDATE {SCHEMA}.visitors SET username = $2, full_name = $3 "
                "WHERE user_id = $1", user_id, username, full_name)
        return True
    except Exception as e:
        logging.error(f"Не удалось дописать имя посетителя: {type(e).__name__}: {e}")
        return False


async def forget_visitor(user_id: int) -> bool:
    """Удаление посетителя из журналов — по просьбе владельца"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(f"DELETE FROM {SCHEMA}.visitors WHERE user_id = $1", user_id)
            await conn.execute(f"DELETE FROM {SCHEMA}.user_logs WHERE user_id = $1", user_id)
        return True
    except Exception as e:
        logging.error(f"Не удалось удалить посетителя: {type(e).__name__}: {e}")
        return False


# Всё, где человек хранится по своему номеру. Перечислено явно, а не
# найдено перебором таблиц: обещание «удалим всё» должно быть проверяемо
# глазами, а новая таблица с user_id обязана попадать сюда осознанно.
PERSONAL_TABLES = (
    "visitors", "user_logs", "users", "subscriptions", "skill_access",
    "match_alerts", "match_picks", "lang_progress", "ai_limits",
    "user_answers", "puzzle_answers", "rally_scores", "tennis_scores",
    "race_scores",
    # Участники конкурса: там имя и телефон. Таблицу завели позже
    # остальных и сюда внести забыли — человек, попросивший себя
    # удалить, оставался бы в ней вместе с номером.
    "konkurs_members",
)

# Тут человек записан не под именем user_id. Пары «таблица — колонка»
# перечислены отдельно, потому что удаление по чужому имени колонки
# молча не сработало бы: запрос падает, а ошибка глотается.
PERSONAL_BY_COLUMN = (
    ("lang_reviews", "reviewer"),
)

# Партию в чужом чате удалять нельзя — доска висит в переписке у других
# людей, и они не виноваты. Поэтому имя стирается, а поле остаётся.
ANONYMISE = (
    ("xo_games", "x_id", "x_name"),
    ("xo_games", "o_id", "o_name"),
    ("checkers_games", "w_id", "w_name"),
    ("checkers_games", "b_id", "b_name"),
)

# Настройки с номером в ключе: место для погоды, ход урока, ступень языка.
PERSONAL_SETTINGS = (
    "wx_place_{id}", "lang_state_{id}", "course_state_{id}",
    "lang_check_wait_{id}", "lang_check_ui_{id}", "lang_checker_{id}",
)
PERSONAL_SETTING_PREFIXES = ("lang_level_{id}_",)


async def forget_everything(user_id: int) -> bool:
    """Стереть человека целиком — по его собственной просьбе.

    Записи об оплатах не трогаем: это бухгалтерия, и человеку об этом
    сказано на экране. Отсутствие таблицы не останавливает удаление —
    иначе одна забытая миграция оставила бы данные лежать.
    """
    async def wipe():
        pool = await get_pool()
        async with pool.acquire() as conn:
            for table in PERSONAL_TABLES:
                try:
                    await conn.execute(
                        f"DELETE FROM {SCHEMA}.{table} WHERE user_id = $1", user_id)
                except Exception as e:
                    logging.warning(f"Удаление из {table} не прошло: {e}")

            for table, column in PERSONAL_BY_COLUMN:
                try:
                    await conn.execute(
                        f"DELETE FROM {SCHEMA}.{table} WHERE {column} = $1", user_id)
                except Exception as e:
                    logging.warning(f"Удаление из {table} не прошло: {e}")

            for table, column, name in ANONYMISE:
                try:
                    await conn.execute(
                        f"UPDATE {SCHEMA}.{table} SET {column} = NULL, {name} = '' "
                        f"WHERE {column} = $1", user_id)
                except Exception as e:
                    logging.warning(f"Обезличивание в {table} не прошло: {e}")

            keys = [pattern.format(id=user_id) for pattern in PERSONAL_SETTINGS]
            await conn.execute(
                f"DELETE FROM {SCHEMA}.settings WHERE key = ANY($1::text[])", keys)
            for prefix in PERSONAL_SETTING_PREFIXES:
                await conn.execute(
                    f"DELETE FROM {SCHEMA}.settings WHERE key LIKE $1",
                    prefix.format(id=user_id) + "%")
        return True

    try:
        return bool(await retry_write("Удаление данных человека", wipe))
    except Exception as e:
        logging.error(f"Не удалось стереть данные: {type(e).__name__}: {e}")
        return False


# --- ДАЙДЖЕСТ-КАНАЛ ---

# Откуда брать материал для каждого раздела: таблица, поле идентификатора и
# условие отбора. Держим одним местом, чтобы добавление раздела было строкой.
DIGEST_SOURCES = {
    "genetics": ("articles", "section = 'genetics'"),
    "recipes": ("recipes", "TRUE"),
    "travel": ("travel_places", "TRUE"),
    "books": ("books", "TRUE"),
}


async def next_for_digest(section: str):
    """id самого раннего ещё не опубликованного материала раздела.

    Идём от старых к новым: канал пустой, и архив логичнее выкладывать
    по порядку, а не начинать с последнего поста.
    """
    source = DIGEST_SOURCES.get(section)
    if not source:
        return None
    table, condition = source
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetchval(
                f"""SELECT id FROM {SCHEMA}.{table}
                    WHERE {condition} AND id NOT IN (
                        SELECT item_id FROM {SCHEMA}.digest_log WHERE section = $1)
                    ORDER BY id LIMIT 1""", section)
    except Exception as e:
        logging.error(f"БД недоступна при выборе материала для дайджеста: {e}")
        return None


async def oldest_published(section: str, min_days: int = 30):
    """id материала, вышедшего дольше всего назад — кандидат на напоминание.

    Порог в днях обязателен: повтор через неделю читается как сбой, а через
    месяц — как «а помните».
    """
    source = DIGEST_SOURCES.get(section)
    if not source:
        return None
    table, condition = source
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetchval(
                f"""SELECT l.item_id FROM {SCHEMA}.digest_log l
                    JOIN {SCHEMA}.{table} t ON t.id = l.item_id
                    WHERE l.section = $1 AND {condition}
                      AND l.published_at < NOW() - ($2 || ' days')::interval
                    ORDER BY l.published_at LIMIT 1""", section, str(min_days))
    except Exception as e:
        logging.error(f"Кандидат на повтор не найден: {e}")
        return None


async def mark_repeated(section: str, item_id: int, message_id: int = None) -> bool:
    """Отмечает повторный выход: материал уходит в конец очереди повторов"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"UPDATE {SCHEMA}.digest_log SET published_at = CURRENT_TIMESTAMP, "
                "times = times + 1, message_id = COALESCE($3, message_id) "
                "WHERE section = $1 AND item_id = $2", section, item_id, message_id)
        return True
    except Exception as e:
        logging.error(f"Повтор не отмечен: {e}")
        return False


async def reset_digest(with_channels: bool = False) -> dict:
    """Забывает всё, что канал уже публиковал, и начинает с чистого листа.

    Стирается история публикаций и отметки слотов — сам материал остаётся.
    with_channels дополнительно забывает номера постов в справочниках:
    это нужно, только если их каналы тоже вычищены, иначе бот потеряет
    связь с живыми постами и выложит их заново.
    """
    out = {}
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            done = await conn.execute(f"DELETE FROM {SCHEMA}.digest_log")
            out["публикаций забыто"] = int(done.rsplit(" ", 1)[-1] or 0)

            done = await conn.execute(
                f"DELETE FROM {SCHEMA}.settings WHERE key LIKE 'digest_slot_%' "
                "OR key LIKE 'digest_fail_%' "
                "OR key IN ('digest_sport_n', 'digest_last_section', "
                "'digest_last_at', 'digest_last_error')")
            out["служебных отметок"] = int(done.rsplit(" ", 1)[-1] or 0)

            if with_channels:
                for table in ("travel_places", "books"):
                    done = await conn.execute(
                        f"UPDATE {SCHEMA}.{table} SET channel_msg_id = NULL "
                        "WHERE channel_msg_id IS NOT NULL")
                    out[f"номеров постов ({table})"] = int(done.rsplit(" ", 1)[-1] or 0)
        _settings_cache.clear()
        return out
    except Exception as e:
        logging.error(f"Сброс не выполнен: {e}")
        return {"ошибка": str(e)[:120]}


async def next_candidates(section: str, limit: int = 12):
    """Несколько ближайших неопубликованных, а не один.

    Публикатору нужен выбор: если первый не проходит проверку — длинный
    текст, нет фотографии, — он не публикуется, а очередь идёт дальше.
    С одним кандидатом раздел вставал бы на нём насмерть.
    """
    source = DIGEST_SOURCES.get(section)
    if not source:
        return []
    table, condition = source
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""SELECT id FROM {SCHEMA}.{table}
                    WHERE {condition} AND id NOT IN (
                        SELECT item_id FROM {SCHEMA}.digest_log WHERE section = $1)
                    ORDER BY id LIMIT $2""", section, limit)
        return [r["id"] for r in rows]
    except Exception as e:
        logging.error(f"Кандидаты для дайджеста недоступны: {e}")
        return []


async def section_stock(section: str):
    """(всего, уже вышло, осталось) материалов раздела.

    Раздел выходит раз в день, поэтому «осталось» — это ещё и число
    дней, которые он проживёт без пополнения. Знать это заранее важнее,
    чем узнать в день, когда публиковать стало нечего.
    """
    source = DIGEST_SOURCES.get(section)
    if not source:
        return 0, 0, 0
    table, condition = source
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            total = await conn.fetchval(
                f"SELECT COUNT(*) FROM {SCHEMA}.{table} WHERE {condition}") or 0
            used = await conn.fetchval(
                f"""SELECT COUNT(*) FROM {SCHEMA}.{table}
                    WHERE {condition} AND id IN (
                        SELECT item_id FROM {SCHEMA}.digest_log
                        WHERE section = $1)""", section) or 0
        return total, used, max(0, total - used)
    except Exception as e:
        logging.error(f"Запасы раздела {section} недоступны: {e}")
        return 0, 0, 0


async def mark_published(section: str, item_id: int, message_id: int = None) -> bool:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"INSERT INTO {SCHEMA}.digest_log (section, item_id, message_id) "
                "VALUES ($1, $2, $3) ON CONFLICT (section, item_id) DO NOTHING",
                section, item_id, message_id)
        return True
    except Exception as e:
        logging.error(f"Не удалось отметить публикацию: {type(e).__name__}: {e}")
        return False


async def digest_stats():
    """Сколько материалов опубликовано и сколько осталось по каждому разделу"""
    out = {}
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            for section, (table, condition) in DIGEST_SOURCES.items():
                total = await conn.fetchval(
                    f"SELECT COUNT(*) FROM {SCHEMA}.{table} WHERE {condition}") or 0
                done = await conn.fetchval(
                    f"SELECT COUNT(*) FROM {SCHEMA}.digest_log WHERE section = $1",
                    section) or 0
                out[section] = {"total": total, "published": done}
    except Exception as e:
        logging.error(f"БД недоступна при сводке дайджеста: {e}")
    return out


# --- ЖУРНАЛ ОПЕРАЦИЙ (общий для всех ботов) ---

async def add_transaction(source: str, kind: str, asset: str, asset_kind: str,
                          amount, amount_ils=None, rate_ils=None, rate_at=None,
                          category: str = None, note: str = None,
                          external_id: str = None, occurred_at=None,
                          owner: str = "self") -> str:
    """Записывает операцию. 'added' | 'duplicate' | 'error:<причина>'.

    external_id — идентификатор со стороны платёжной системы (charge_id у
    Telegram, хеш у крипты). По нему повторная обработка одного и того же
    платежа не задваивает запись.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            inserted = await conn.fetchval(
                f"""INSERT INTO {FINANCE_SCHEMA}.transactions
                    (owner, source, kind, asset, asset_kind, amount, amount_ils,
                     rate_ils, rate_at, category, note, external_id, occurred_at)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12,
                            COALESCE($13, CURRENT_TIMESTAMP))
                    ON CONFLICT (source, external_id) DO NOTHING RETURNING id""",
                owner, source, kind, asset, asset_kind, amount, amount_ils,
                rate_ils, rate_at, category, note, external_id, occurred_at
            )
        return "added" if inserted else "duplicate"
    except Exception as e:
        logging.error(f"Не удалось записать операцию: {type(e).__name__}: {e}")
        return f"error:{type(e).__name__}: {e}"


async def get_transactions(limit: int = 20, offset: int = 0, since=None):
    """Операции, свежие первыми"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            if since:
                rows = await conn.fetch(
                    f"SELECT * FROM {FINANCE_SCHEMA}.transactions "
                    "WHERE occurred_at >= $1 ORDER BY occurred_at DESC "
                    "LIMIT $2 OFFSET $3", since, limit, offset)
            else:
                rows = await conn.fetch(
                    f"SELECT * FROM {FINANCE_SCHEMA}.transactions "
                    "ORDER BY occurred_at DESC LIMIT $1 OFFSET $2", limit, offset)
        return [dict(r) for r in rows]
    except Exception as e:
        logging.error(f"БД недоступна при чтении операций: {e}")
        return []


async def turnover(year: int) -> dict:
    """Оборот за год: сумма в шекелях, сколько операций и сколько без пересчёта.

    Непересчитанные считаем отдельно — иначе цифра оборота выглядела бы
    достоверной, будучи неполной.
    """
    empty = {"income_ils": 0.0, "expense_ils": 0.0, "count": 0, "unconverted": 0}
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"""SELECT
                    COALESCE(SUM(amount_ils) FILTER (WHERE kind = 'income'), 0) AS income,
                    COALESCE(SUM(amount_ils) FILTER (WHERE kind = 'expense'), 0) AS expense,
                    COUNT(*) AS cnt,
                    COUNT(*) FILTER (WHERE amount_ils IS NULL) AS unconverted
                    FROM {FINANCE_SCHEMA}.transactions
                    WHERE EXTRACT(YEAR FROM occurred_at) = $1""", year)
    except Exception as e:
        logging.error(f"БД недоступна при подсчёте оборота: {e}")
        return empty

    if not row:
        return empty
    return {"income_ils": float(row["income"]), "expense_ils": float(row["expense"]),
            "count": row["cnt"], "unconverted": row["unconverted"]}


async def totals_by_asset(year: int):
    """Сколько накоплено в каждом активе — звёзды и крипта живут своей жизнью
    и в шекелях появляются только при выводе."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""SELECT asset, asset_kind,
                    SUM(amount) FILTER (WHERE kind = 'income') AS income,
                    SUM(amount) FILTER (WHERE kind = 'withdrawal') AS withdrawn
                    FROM {FINANCE_SCHEMA}.transactions
                    WHERE EXTRACT(YEAR FROM occurred_at) = $1
                    GROUP BY asset, asset_kind ORDER BY asset_kind, asset""", year)
        return [dict(r) for r in rows]
    except Exception as e:
        logging.error(f"БД недоступна при сводке по активам: {e}")
        return []


async def sales(days: int = 60) -> list:
    """Продажи доступа за период — для сверки с «Моим налогом».

    Звёзды и рубли лежат в одной таблице, но в разных валютах: сводить
    их в одно число нельзя, поэтому отдаём как есть, а считает уже экран.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""SELECT asset, amount, note, occurred_at
                    FROM {FINANCE_SCHEMA}.transactions
                    WHERE kind = 'income' AND category = 'subscription'
                      AND occurred_at > CURRENT_TIMESTAMP - ($1 || ' days')::interval
                    ORDER BY occurred_at DESC""", str(days))
        return [dict(r) for r in rows]
    except Exception as e:
        logging.error(f"Продажи недоступны: {e}")
        return []


# --- НАСТРОЙКИ, МЕНЯЕМЫЕ ИЗ БОТА ---

async def save_cartoon(user_id: int, story: str, board_json: str):
    """Сохраняет раскадровку и возвращает её номер — он же адрес просмотра"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetchval(
                f"INSERT INTO {SCHEMA}.cartoons (user_id, story, board) "
                "VALUES ($1, $2, $3) RETURNING id", user_id, story, board_json)
    except Exception as e:
        logging.error(f"Мультфильм не сохранён: {e}")
        return None


MAX_OWN_CHARACTERS = 8      # больше не помещается в подсказку раскадровщику


async def add_own_character(user_id: int, name: str, kind: str, data: bytes,
                            mime: str) -> str:
    """Сохраняет присланный рисунок. «занято», если имя уже есть у автора."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            count = await conn.fetchval(
                f"SELECT COUNT(*) FROM {SCHEMA}.own_characters WHERE user_id = $1", user_id)
            if count >= MAX_OWN_CHARACTERS:
                return "лимит"
            done = await conn.execute(
                f"INSERT INTO {SCHEMA}.own_characters (user_id, token, name, kind, mime, data) "
                "VALUES ($1, $2, $3, $4, $5, $6) ON CONFLICT (user_id, lower_name) DO NOTHING",
                user_id, secrets.token_urlsafe(16), name, kind, mime, data)
            return "ok" if done.endswith("1") else "занято"
    except Exception as e:
        logging.error(f"Персонаж не сохранён: {e}")
        return "ошибка"


async def own_characters(user_id: int):
    """[(id, имя, вид)] персонажей автора — без самих картинок"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT id, name, kind, token FROM {SCHEMA}.own_characters "
                "WHERE user_id = $1 ORDER BY id", user_id)
        return [(r["id"], r["name"], r["kind"], r["token"]) for r in rows]
    except Exception as e:
        logging.error(f"Персонажи недоступны: {e}")
        return []


async def own_character_by_token(token: str):
    """(байты, тип) по случайному адресу — так картинку отдаёт страница"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT data, mime FROM {SCHEMA}.own_characters WHERE token = $1", token)
        return (row["data"], row["mime"]) if row else None
    except Exception as e:
        logging.error(f"Рисунок персонажа не читается: {e}")
        return None


async def own_character_image(char_id: int, user_id: int = None):
    """(байты, тип) рисунка. user_id ограничивает выдачу автором."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            if user_id is None:
                row = await conn.fetchrow(
                    f"SELECT data, mime FROM {SCHEMA}.own_characters WHERE id = $1", char_id)
            else:
                row = await conn.fetchrow(
                    f"SELECT data, mime FROM {SCHEMA}.own_characters "
                    "WHERE id = $1 AND user_id = $2", char_id, user_id)
        return (row["data"], row["mime"]) if row else None
    except Exception as e:
        logging.error(f"Рисунок персонажа не читается: {e}")
        return None


async def delete_own_character(char_id: int, user_id: int) -> bool:
    """Удаляет — только собственного: чужой не тронуть даже зная номер"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            done = await conn.execute(
                f"DELETE FROM {SCHEMA}.own_characters WHERE id = $1 AND user_id = $2",
                char_id, user_id)
        return done.endswith("1")
    except Exception as e:
        logging.error(f"Персонаж не удалён: {e}")
        return False


async def save_cartoon_frames(cartoon_id: int, frames) -> int:
    """Кладёт нарисованные кадры. frames — [(номер сцены, байты, тип)]"""
    if not frames:
        return 0
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.executemany(
                f"INSERT INTO {SCHEMA}.cartoon_frames (cartoon_id, scene_index, mime, data) "
                "VALUES ($1, $2, $3, $4) ON CONFLICT (cartoon_id, scene_index) DO NOTHING",
                [(cartoon_id, i, mime, data) for i, data, mime in frames])
        return len(frames)
    except Exception as e:
        logging.error(f"Кадры не сохранены: {e}")
        return 0


async def cartoon_frame(cartoon_id: int, scene_index: int):
    """(байты, тип) одного кадра либо None"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT data, mime FROM {SCHEMA}.cartoon_frames "
                "WHERE cartoon_id = $1 AND scene_index = $2", cartoon_id, scene_index)
        return (row["data"], row["mime"]) if row else None
    except Exception as e:
        logging.error(f"Кадр не читается: {e}")
        return None


async def cartoon_frame_list(cartoon_id: int):
    """Номера сцен, для которых кадр нарисован"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT scene_index FROM {SCHEMA}.cartoon_frames "
                "WHERE cartoon_id = $1 ORDER BY scene_index", cartoon_id)
        return [r["scene_index"] for r in rows]
    except Exception as e:
        logging.error(f"Список кадров недоступен: {e}")
        return []


async def get_cartoon(cartoon_id: int):
    """Раскадровка в виде строки JSON либо None"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetchval(
                f"SELECT board FROM {SCHEMA}.cartoons WHERE id = $1", cartoon_id)
    except Exception as e:
        logging.error(f"Мультфильм не читается: {e}")
        return None


async def save_race_score(user_id: int, name: str, score: int):
    """Сохраняет результат и возвращает (место в таблице, личный рекорд).

    Храним лучший результат игрока, а не каждый заезд: таблица рекордов из
    двадцати строк одного упорного человека никому не интересна.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            best = await conn.fetchval(
                f"""INSERT INTO {SCHEMA}.race_scores (user_id, name, best, played)
                    VALUES ($1, $2, $3, 1)
                    ON CONFLICT (user_id) DO UPDATE
                    SET best = GREATEST(race_scores.best, EXCLUDED.best),
                        name = EXCLUDED.name,
                        played = race_scores.played + 1,
                        updated_at = CURRENT_TIMESTAMP
                    RETURNING best""",
                user_id, name, score)
            place = await conn.fetchval(
                f"SELECT COUNT(*) + 1 FROM {SCHEMA}.race_scores WHERE best > $1", best)
        return place, best
    except Exception as e:
        logging.error(f"Не удалось сохранить результат гонки: {e}")
        return None, score


async def race_top(limit: int = 10):
    """(id, имя, рекорд) лучших игроков"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT user_id, name, best FROM {SCHEMA}.race_scores "
                "ORDER BY best DESC, updated_at LIMIT $1", limit)
        return [(r["user_id"], r["name"], r["best"]) for r in rows]
    except Exception as e:
        logging.error(f"Таблица рекордов недоступна: {e}")
        return []


# --- КРЕСТИКИ-НОЛИКИ ---

XO_FIELDS = ("id, chat_id, inline_id, board, turn, x_id, o_id, "
             "x_name, o_name, finished")


async def xo_new(chat_id: int = None, inline_id: str = None):
    """Новое поле. Возвращает игру словарём либо None.

    Игра, отправленная через строку запроса, живёт не в чате, а в
    сообщении: у неё нет chat_id, зато есть inline_id — по нему её потом
    и находят.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"INSERT INTO {SCHEMA}.xo_games (chat_id, inline_id) "
                f"VALUES ($1, $2) RETURNING {XO_FIELDS}", chat_id, inline_id)
        return dict(row) if row else None
    except Exception as e:
        logging.error(f"Поле не создалось: {e}")
        return None


async def xo_by_inline(inline_id: str):
    """Поле пересланной игры. Создаётся при первом же касании."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT {XO_FIELDS} FROM {SCHEMA}.xo_games "
                "WHERE inline_id = $1", inline_id)
        return dict(row) if row else None
    except Exception as e:
        logging.error(f"Поле не читается: {e}")
        return None


async def xo_get(game_id: int):
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT {XO_FIELDS} FROM {SCHEMA}.xo_games WHERE id = $1",
                game_id)
        return dict(row) if row else None
    except Exception as e:
        logging.error(f"Поле не читается: {e}")
        return None


async def xo_save(game: dict) -> bool:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"""UPDATE {SCHEMA}.xo_games
                    SET board = $1, turn = $2, x_id = $3, o_id = $4,
                        x_name = $5, o_name = $6, finished = $7
                    WHERE id = $8""",
                game["board"], game["turn"], game.get("x_id"), game.get("o_id"),
                game.get("x_name"), game.get("o_name"),
                bool(game.get("finished")), game["id"])
        return True
    except Exception as e:
        logging.error(f"Ход не сохранился: {e}")
        return False


async def save_tennis_score(user_id: int, name: str, score: int):
    """Результат розыгрыша: (место в таблице, личный рекорд)"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            best = await conn.fetchval(
                f"""INSERT INTO {SCHEMA}.tennis_scores (user_id, name, best, played)
                    VALUES ($1, $2, $3, 1)
                    ON CONFLICT (user_id) DO UPDATE
                    SET best = GREATEST(tennis_scores.best, EXCLUDED.best),
                        name = EXCLUDED.name,
                        played = tennis_scores.played + 1,
                        updated_at = CURRENT_TIMESTAMP
                    RETURNING best""",
                user_id, name, score)
            place = await conn.fetchval(
                f"SELECT COUNT(*) + 1 FROM {SCHEMA}.tennis_scores WHERE best > $1", best)
        return place, best
    except Exception as e:
        logging.error(f"Не удалось сохранить результат тенниса: {e}")
        return None, score


# --- ЯЗЫКОВЫЕ УРОКИ ---

async def lang_known(user_id: int) -> set:
    """Карточки, которые человек уже видел"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT card_id FROM {SCHEMA}.lang_progress WHERE user_id = $1",
                user_id)
        return {r["card_id"] for r in rows}
    except Exception as e:
        logging.error(f"Прогресс языка недоступен: {e}")
        return set()


async def lang_seen(user_id: int, card_id: str, right: bool) -> bool:
    """Отметить показ карточки. Верный ответ усиливает, ошибка ослабляет."""
    step = 1 if right else -1
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"""INSERT INTO {SCHEMA}.lang_progress
                        (user_id, card_id, strength, seen)
                    VALUES ($1, $2, GREATEST(0, $3), 1)
                    ON CONFLICT (user_id, card_id) DO UPDATE
                    SET strength = GREATEST(0, LEAST(5,
                            lang_progress.strength + $3)),
                        seen = lang_progress.seen + 1,
                        updated_at = CURRENT_TIMESTAMP""",
                user_id, card_id, step)
        return True
    except Exception as e:
        logging.error(f"Прогресс языка не сохранился: {e}")
        return False


async def lang_stats(user_id: int) -> dict:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"""SELECT COUNT(*) AS cards,
                           COUNT(*) FILTER (WHERE strength >= 3) AS strong,
                           COALESCE(SUM(seen), 0) AS answers
                    FROM {SCHEMA}.lang_progress WHERE user_id = $1""", user_id)
        return dict(row) if row else {"cards": 0, "strong": 0, "answers": 0}
    except Exception as e:
        logging.error(f"Счёт языка недоступен: {e}")
        return {"cards": 0, "strong": 0, "answers": 0}


async def subscribers_of(prefix: str, slot: str) -> list:
    """Кто выбрал этот блок. Ищем прямо в настройках, без своей таблицы:
    подписка — это строка на человека, и заводить ради неё схему дорого."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""SELECT key, value FROM {SCHEMA}.settings
                    WHERE key LIKE $1 AND value <> ''""", prefix + "%")
    except Exception as e:
        logging.error(f"Подписчики недоступны: {e}")
        return []

    out = []
    for row in rows:
        if slot not in (row["value"] or "").split(","):
            continue
        try:
            out.append(int(row["key"][len(prefix):]))
        except ValueError:
            continue
    return out


async def settings_like(prefix: str) -> list:
    """(ключ, значение) всех непустых настроек с этим началом.

    То же, что subscribers_of, но без разбора значения: метки читателя
    лежат строкой JSON, и решать, подходит ли она, должен тот, кто её
    понимает.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""SELECT key, value FROM {SCHEMA}.settings
                    WHERE key LIKE $1 AND value <> ''""", prefix + "%")
    except Exception as e:
        logging.error(f"Настройки по «{prefix}» недоступны: {e}")
        return []
    return [(row["key"], row["value"]) for row in rows]


# --- ДОСТУП К НАВЫКАМ ---
#
# Даты храним наивным UTC: в этих колонках TIMESTAMP без зоны, и осознанное
# время с зоной легло бы туда со сдвигом.

async def grant_skill(user_id: int, skill: str, days: int, source: str = "") -> bool:
    """Открыть или продлить доступ. Продление считается от конца, а не от
    сегодня: иначе человек, заплативший заранее, теряет остаток."""
    async def write():
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"""INSERT INTO {SCHEMA}.skill_access
                        (user_id, skill, expires_at, source)
                    VALUES ($1, $2, CURRENT_TIMESTAMP + ($3 || ' days')::interval, $4)
                    ON CONFLICT (user_id, skill) DO UPDATE
                    SET expires_at = GREATEST(skill_access.expires_at,
                                              CURRENT_TIMESTAMP)
                                     + ($3 || ' days')::interval,
                        source = $4,
                        updated_at = CURRENT_TIMESTAMP""",
                user_id, skill, str(days), source[:64] or None)
        return True

    try:
        return await retry_write("Доступ к навыку", write)
    except Exception as e:
        logging.error(f"Доступ не открылся: {e}")
        return False


async def skill_until(user_id: int, skill: str):
    """До какого числа открыто, либо None"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetchval(
                f"""SELECT expires_at FROM {SCHEMA}.skill_access
                    WHERE user_id = $1 AND skill = $2
                      AND expires_at > CURRENT_TIMESTAMP""", user_id, skill)
    except Exception as e:
        logging.error(f"Доступ к навыку недоступен: {e}")
        return None


async def skills_of(user_id: int) -> dict:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""SELECT skill, expires_at FROM {SCHEMA}.skill_access
                    WHERE user_id = $1 AND expires_at > CURRENT_TIMESTAMP""",
                user_id)
        return {r["skill"]: r["expires_at"] for r in rows}
    except Exception as e:
        logging.error(f"Список навыков недоступен: {e}")
        return {}


# --- ПРОВЕРКА ОЗВУЧКИ ---
#
# Огласовщик ошибается, и услышать это может только человек, говорящий на
# языке. Его ответы — не статистика, а правки: каждая относится к
# конкретной фразе и живёт до тех пор, пока он же её не переслушает.

async def save_review(code: str, phrase: str, reviewer: int, name: str,
                      verdict: str, note: str = "", voice_id: str = "") -> bool:
    async def write():
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"""INSERT INTO {SCHEMA}.lang_reviews
                        (code, phrase, reviewer, reviewer_name, verdict,
                         note, voice_id)
                    VALUES ($1, $2, $3, $4, $5, $6, $7)
                    ON CONFLICT (code, phrase, reviewer) DO UPDATE
                    SET verdict = $5, note = $6, voice_id = $7,
                        reviewer_name = $4,
                        created_at = CURRENT_TIMESTAMP""",
                code, phrase, reviewer, name[:64], verdict,
                note[:500] or None, voice_id or None)
        return True

    try:
        return await retry_write("Проверка озвучки", write)
    except Exception as e:
        logging.error(f"Отзыв о произношении не сохранился: {e}")
        return False


async def review_note(code: str, phrase: str, reviewer: int, note: str = "",
                      voice_id: str = "") -> bool:
    """Замечание к уже отмеченной фразе: голосом или словами"""
    async def write():
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"""UPDATE {SCHEMA}.lang_reviews
                    SET note = COALESCE($4, note), voice_id = COALESCE($5, voice_id)
                    WHERE code = $1 AND phrase = $2 AND reviewer = $3""",
                code, phrase, reviewer, note[:500] or None, voice_id or None)
        return True

    try:
        return await retry_write("Замечание к озвучке", write)
    except Exception as e:
        logging.error(f"Замечание не сохранилось: {e}")
        return False


async def reviewed_by(code: str, reviewer: int) -> set:
    """Фразы, которые этот человек уже послушал"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""SELECT phrase FROM {SCHEMA}.lang_reviews
                    WHERE code = $1 AND reviewer = $2""", code, reviewer)
        return {r["phrase"] for r in rows}
    except Exception as e:
        logging.error(f"Проверенное недоступно: {e}")
        return set()


async def reviews(code: str, only_bad: bool = False) -> list:
    """Все отзывы о языке, спорные — первыми"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""SELECT phrase, verdict, note, voice_id, reviewer,
                           reviewer_name, created_at
                    FROM {SCHEMA}.lang_reviews
                    WHERE code = $1 {"AND verdict = 'bad'" if only_bad else ""}
                    ORDER BY verdict, created_at DESC""", code)
        return [dict(r) for r in rows]
    except Exception as e:
        logging.error(f"Отзывы о произношении недоступны: {e}")
        return []


async def save_rally_score(user_id: int, name: str, score: int):
    """Самый длинный розыгрыш: (место в таблице, личный рекорд)"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            best = await conn.fetchval(
                f"""INSERT INTO {SCHEMA}.rally_scores (user_id, name, best, played)
                    VALUES ($1, $2, $3, 1)
                    ON CONFLICT (user_id) DO UPDATE
                    SET best = GREATEST(rally_scores.best, EXCLUDED.best),
                        name = EXCLUDED.name,
                        played = rally_scores.played + 1,
                        updated_at = CURRENT_TIMESTAMP
                    RETURNING best""",
                user_id, name, score)
            # Попытка — отдельной строкой: круг сетки берёт максимум за
            # своё окно, а не рекорд за всё время
            await conn.execute(
                f"INSERT INTO {SCHEMA}.rally_attempts (user_id, score) "
                f"VALUES ($1, $2)", user_id, score)
            place = await conn.fetchval(
                f"SELECT COUNT(*) + 1 FROM {SCHEMA}.rally_scores WHERE best > $1",
                best)
        return place, best
    except Exception as e:
        logging.error(f"Не удалось сохранить розыгрыш: {e}")
        return None, score


async def rally_top(limit: int = 10):
    """(id, имя, рекорд) — самые длинные розыгрыши"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT user_id, name, best FROM {SCHEMA}.rally_scores "
                "ORDER BY best DESC, updated_at LIMIT $1", limit)
        return [(r["user_id"], r["name"], r["best"]) for r in rows]
    except Exception as e:
        logging.error(f"Таблица розыгрышей недоступна: {e}")
        return []


async def tennis_top(limit: int = 10):
    """(id, имя, рекорд) лучших игроков в теннис"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT user_id, name, best FROM {SCHEMA}.tennis_scores "
                "ORDER BY best DESC, updated_at LIMIT $1", limit)
        return [(r["user_id"], r["name"], r["best"]) for r in rows]
    except Exception as e:
        logging.error(f"Таблица рекордов тенниса недоступна: {e}")
        return []


async def all_user_ids() -> list[tuple[int, str]]:
    """(id, язык) всех, кто когда-либо запускал бота — для разовой рассылки.

    Язык нужен вместе с id: рассылка на четырёх языках, и добирать его
    отдельным запросом на каждого адресата было бы разорительно.
    """
    pool = await get_pool()
    if not pool:
        return []
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT user_id, COALESCE(lang, 'ru') FROM {SCHEMA}.users ORDER BY user_id")
        return [(r[0], r[1]) for r in rows]
    except Exception as e:
        logging.error(f"Не удалось получить список пользователей: {e}")
        return []


_settings_cache: dict[str, str] = {}


_unsaved_settings: set = set()
_flushing = False


async def _flush_settings():
    """Дописать настройки, не легшие в базу, пока она молчала"""
    global _flushing
    if _flushing or not _unsaved_settings:
        return
    _flushing = True
    try:
        for key in list(_unsaved_settings):
            value = _settings_cache.get(key)
            if value is None:
                _unsaved_settings.discard(key)
                continue
            try:
                pool = await get_pool()
                async with pool.acquire() as conn:
                    await conn.execute(
                        f"INSERT INTO {SCHEMA}.settings (key, value) VALUES ($1, $2) "
                        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                        key, value)
                _unsaved_settings.discard(key)
                logging.info(f"Настройка {key} дописана после возвращения базы")
            except Exception as e:
                logging.warning(f"Настройка {key} всё ещё не пишется: {e}")
                break
    finally:
        _flushing = False


async def get_setting(key: str, default: str = None):
    """Значение из базы; при недоступности базы — последнее известное.

    Кэш обязателен: пароли спрашиваются на каждом входе в закрытый раздел,
    а лишний поход в базу на каждое нажатие бот заметно замедляет.
    """
    if key in _settings_cache:
        return _settings_cache[key]
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            value = await conn.fetchval(
                f"SELECT value FROM {SCHEMA}.settings WHERE key = $1", key)
        if value is not None:
            _settings_cache[key] = value
            return value
    except Exception as e:
        logging.error(f"БД недоступна при чтении настройки {key}: {e}")
    return default


async def set_setting(key: str, value: str) -> bool:
    _settings_cache[key] = value

    async def write():
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"INSERT INTO {SCHEMA}.settings (key, value) VALUES ($1, $2) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", key, value)
        return True

    try:
        ok = await retry_write(f"настройка {key}", write)
    except Exception as e:
        # Пока база лежит, настройка живёт в памяти процесса и работает.
        # Но перезапуск её потеряет, поэтому помним, что она не легла, и
        # дописываем, как только база ответит.
        _unsaved_settings.add(key)
        logging.error(f"Не удалось сохранить настройку {key}: {type(e).__name__}: {e}")
        note_error(f"настройка {key}", e)
        return False

    _unsaved_settings.discard(key)
    await _flush_settings()
    return ok


# --- ПОСТЫ ТЕМАТИЧЕСКИХ КАНАЛОВ (база знаний по разделам) ---

async def add_article(section: str, title: str, text_content: str, photo_file_id: str,
                      video_file_id: str, link_url: str, source_key: str) -> str:
    """Сохраняет пост в базу знаний раздела. 'added' | 'duplicate' | 'error:<причина>'"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            inserted = await conn.fetchval(
                f"INSERT INTO {SCHEMA}.articles "
                "(section, title, text_content, photo_file_id, video_file_id, link_url, source_key) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7) "
                "ON CONFLICT (source_key) DO NOTHING RETURNING id",
                section, title, text_content, photo_file_id, video_file_id, link_url, source_key
            )
        return "added" if inserted else "duplicate"
    except Exception as e:
        logging.error(f"Не удалось сохранить пост раздела: {type(e).__name__}: {e}")
        return f"error:{type(e).__name__}: {e}"


async def count_articles(section: str) -> int:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetchval(
                f"SELECT COUNT(*) FROM {SCHEMA}.articles WHERE section = $1", section) or 0
    except Exception as e:
        logging.error(f"БД недоступна при подсчёте постов раздела: {e}")
        return 0


async def get_article_titles(section: str, limit: int = 15, offset: int = 0):
    """Страница заголовков в порядке публикации в канале.

    Сортируем по номеру исходного сообщения, зашитому в source_key
    («<чат>:<message_id>»), а не по id записи: порядок пересылки может быть
    любым, а номера сообщений в канале всегда идут по возрастанию. Материалы
    без source_key уходят в конец и упорядочиваются по id.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT id, title FROM {SCHEMA}.articles WHERE section = $1 "
                "ORDER BY CASE WHEN source_key ~ ':[0-9]+$' "
                "THEN split_part(source_key, ':', 2)::bigint END "
                "NULLS LAST, id LIMIT $2 OFFSET $3",
                section, limit, offset
            )
        return [(r["id"], r["title"]) for r in rows]
    except Exception as e:
        logging.error(f"БД недоступна при чтении заголовков раздела: {e}")
        return []


async def update_article_title(article_id: int, title: str) -> bool:
    """Переименовывает материал — заголовки из постов не всегда читаемы"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"UPDATE {SCHEMA}.articles SET title = $1 WHERE id = $2", title, article_id)
        return True
    except Exception as e:
        logging.error(f"Не удалось переименовать материал: {type(e).__name__}: {e}")
        return False


async def update_article_text(article_id: int, text_content: str) -> bool:
    """Заменяет текст материала — им правят главы, импортированные неполностью"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"UPDATE {SCHEMA}.articles SET text_content = $1 WHERE id = $2",
                text_content, article_id)
        return True
    except Exception as e:
        logging.error(f"Не удалось изменить текст материала: {type(e).__name__}: {e}")
        return False


async def clear_article_media(article_id: int) -> bool:
    """Убирает картинку и видео — глава-иллюстрация превращается в обычный пост"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"UPDATE {SCHEMA}.articles SET photo_file_id = NULL, video_file_id = NULL "
                "WHERE id = $1", article_id)
        return True
    except Exception as e:
        logging.error(f"Не удалось убрать медиа: {type(e).__name__}: {e}")
        return False


async def delete_article(article_id: int) -> bool:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(f"DELETE FROM {SCHEMA}.articles WHERE id = $1", article_id)
        return True
    except Exception as e:
        logging.error(f"Не удалось удалить материал: {type(e).__name__}: {e}")
        return False


async def get_articles_raw(section: str):
    """(id, title, text_content) всех материалов — для пересчёта заголовков"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT id, title, text_content FROM {SCHEMA}.articles WHERE section = $1 ORDER BY id",
                section)
        return [(r["id"], r["title"], r["text_content"]) for r in rows]
    except Exception as e:
        logging.error(f"БД недоступна при чтении материалов: {e}")
        return []


async def get_article(article_id: int):
    """(title, text_content, photo_file_id, video_file_id, link_url)"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT title, text_content, photo_file_id, video_file_id, link_url "
                f"FROM {SCHEMA}.articles WHERE id = $1", article_id
            )
        if not row:
            return None
        return (row["title"], row["text_content"], row["photo_file_id"],
                row["video_file_id"], row["link_url"])
    except Exception as e:
        logging.error(f"БД недоступна при чтении поста раздела: {e}")
        return None


# --- ИНДЕКС СТРАН (тон новостей + макропоказатели) ---

async def save_country_index(day, country: str, tone, fx, inflation, gdp_growth, score):
    """Кладёт значения за день; повторный расчёт в тот же день перезаписывает их"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"INSERT INTO {SCHEMA}.country_index "
                "(country, day, tone, fx, inflation, gdp_growth, score) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7) "
                "ON CONFLICT (country, day) DO UPDATE SET "
                "tone = EXCLUDED.tone, fx = EXCLUDED.fx, inflation = EXCLUDED.inflation, "
                "gdp_growth = EXCLUDED.gdp_growth, score = EXCLUDED.score",
                country, day, tone, fx, inflation, gdp_growth, score
            )
    except Exception as e:
        logging.error(f"Не удалось сохранить индекс стран: {type(e).__name__}: {e}")


async def get_latest_index():
    """Самый свежий срез: (дата, {страна: {...показатели}}) либо (None, {})"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            day = await conn.fetchval(f"SELECT MAX(day) FROM {SCHEMA}.country_index")
            if not day:
                return None, {}
            rows = await conn.fetch(
                f"SELECT country, tone, fx, inflation, gdp_growth, score "
                f"FROM {SCHEMA}.country_index WHERE day = $1", day
            )
        return day, {r["country"]: dict(r) for r in rows}
    except Exception as e:
        logging.error(f"БД недоступна при чтении индекса стран: {e}")
        return None, {}


async def get_scores_before(day, days_back: int):
    """Баллы предыдущего среза и его дата: (дата, {страна: балл}).

    Сначала ищем срез недельной давности. Если истории ещё нет — берём самый
    свежий день до текущего: иначе первую неделю после запуска стрелки динамики
    не с чем сравнивать и они вообще не появляются.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            target = await conn.fetchval(
                f"SELECT MAX(day) FROM {SCHEMA}.country_index "
                "WHERE day <= $1::date - $2::int", day, days_back
            )
            if not target:
                target = await conn.fetchval(
                    f"SELECT MAX(day) FROM {SCHEMA}.country_index WHERE day < $1", day
                )
            if not target:
                return None, {}
            rows = await conn.fetch(
                f"SELECT country, score FROM {SCHEMA}.country_index WHERE day = $1", target
            )
        return target, {r["country"]: r["score"] for r in rows}
    except Exception as e:
        logging.error(f"БД недоступна при чтении истории индекса: {e}")
        return None, {}


async def get_last_known_macro(country: str):
    """Последние непустые инфляция и рост ВВП — API Всемирного банка часто
    отваливается, а показатели годовые, поэтому старое значение вполне годится."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT inflation, gdp_growth FROM {SCHEMA}.country_index "
                "WHERE country = $1 AND inflation IS NOT NULL AND gdp_growth IS NOT NULL "
                "ORDER BY day DESC LIMIT 1", country
            )
        return (row["inflation"], row["gdp_growth"]) if row else (None, None)
    except Exception as e:
        logging.error(f"БД недоступна при чтении макроданных: {e}")
        return (None, None)


# --- ФУНКЦИИ ДЛЯ PRO-SHOP (каталог одежды и аксессуаров) ---

async def add_shop_item(gender: str, item_type: str, title: str, description: str,
                        photo_file_id: str, link_url: str, source_key: str) -> str:
    """Сохраняет товар. Возвращает 'added', 'duplicate' или 'error:<причина>'."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            inserted = await conn.fetchval(
                f"INSERT INTO {SCHEMA}.shop_items "
                "(gender, item_type, title, description, photo_file_id, link_url, source_key) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7) "
                "ON CONFLICT (source_key) DO NOTHING RETURNING id",
                gender, item_type, title, description, photo_file_id, link_url, source_key
            )
        return f"added:{inserted}" if inserted else "duplicate"
    except Exception as e:
        logging.error(f"Не удалось сохранить товар: {type(e).__name__}: {e}")
        return f"error:{type(e).__name__}: {e}"


async def move_shop_item(item_id: int, gender: str, item_type: str) -> bool:
    """Переносит товар в другую категорию — на случай ошибки автораскладки"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"UPDATE {SCHEMA}.shop_items SET gender = $1, item_type = $2 WHERE id = $3",
                gender, item_type, item_id
            )
        return True
    except Exception as e:
        logging.error(f"Не удалось перенести товар: {type(e).__name__}: {e}")
        return False


async def get_shop_counts() -> dict:
    """Счётчики всех категорий одним запросом: {(пол, тип): количество}.

    Раньше витрина спрашивала количество отдельно по каждой категории — это
    полтора десятка обращений к базе на одно открытие раздела.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT gender, item_type, COUNT(*) AS n FROM {SCHEMA}.shop_items "
                "GROUP BY gender, item_type"
            )
        return {(r["gender"], r["item_type"]): r["n"] for r in rows}
    except Exception as e:
        logging.error(f"БД недоступна при подсчёте витрины: {e}")
        return {}


async def count_shop_items(gender: str = None, item_type: str = None) -> int:
    """Сколько товаров всего, в разделе пола или в конкретной категории"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            if gender and item_type:
                return await conn.fetchval(
                    f"SELECT COUNT(*) FROM {SCHEMA}.shop_items "
                    "WHERE gender = $1 AND item_type = $2", gender, item_type
                ) or 0
            if gender:
                return await conn.fetchval(
                    f"SELECT COUNT(*) FROM {SCHEMA}.shop_items WHERE gender = $1", gender
                ) or 0
            return await conn.fetchval(f"SELECT COUNT(*) FROM {SCHEMA}.shop_items") or 0
    except Exception as e:
        logging.error(f"БД недоступна при подсчёте товаров: {e}")
        return 0


async def get_shop_titles(gender: str, item_type: str, limit: int = 15, offset: int = 0):
    """Страница списка товаров категории, по алфавиту"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT id, title FROM {SCHEMA}.shop_items "
                "WHERE gender = $1 AND item_type = $2 "
                "ORDER BY lower(title), id LIMIT $3 OFFSET $4",
                gender, item_type, limit, offset
            )
        return [(r["id"], r["title"]) for r in rows]
    except Exception as e:
        logging.error(f"БД недоступна при чтении списка товаров: {e}")
        return []


async def get_shop_item(item_id: int):
    """Карточка товара: (title, description, photo_file_id, link_url)"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT title, description, photo_file_id, link_url "
                f"FROM {SCHEMA}.shop_items WHERE id = $1", item_id
            )
        if not row:
            return None
        return (row["title"], row["description"], row["photo_file_id"], row["link_url"])
    except Exception as e:
        logging.error(f"БД недоступна при чтении товара: {e}")
        return None


# --- ФУНКЦИИ ДЛЯ КНИГ (блок интеллекта) ---

async def get_books(category: str, limit: int = 3):
    """Возвращает последние книги по категории"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT text_content, cover_file_id FROM {SCHEMA}.books "
                "WHERE category = $1 ORDER BY id DESC LIMIT $2",
                category, limit
            )
        return [(r["text_content"], r["cover_file_id"]) for r in rows]
    except Exception as e:
        logging.error(f"БД недоступна при чтении книг: {e}")
        return []

async def add_book_unique(category: str, text: str) -> str:
    """Добавляет книгу, не задваивая: ключ — первая строка с автором
    и названием. Повторный запуск списка обновляет, а не плодит."""
    head = (text or "").strip().split("\n")[0][:200]
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            exists = await conn.fetchval(
                f"SELECT id FROM {SCHEMA}.books WHERE text_content LIKE $1", head + "%")
            if exists:
                await conn.execute(
                    f"UPDATE {SCHEMA}.books SET text_content = $1, category = $2 "
                    "WHERE id = $3", text, category, exists)
                return "updated"
            await conn.execute(
                f"INSERT INTO {SCHEMA}.books (category, text_content) VALUES ($1, $2)",
                category, text)
        return "added"
    except Exception as e:
        logging.error(f"Книга не сохранена: {e}")
        return "error"


async def book_counts() -> dict:
    """Сколько книг на каждой полке"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT category, COUNT(*) AS n FROM {SCHEMA}.books GROUP BY category")
        return {r["category"]: r["n"] for r in rows}
    except Exception as e:
        logging.error(f"Счётчики книг недоступны: {e}")
        return {}


async def set_book_link(book_id: int, url: str) -> bool:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            done = await conn.execute(
                f"UPDATE {SCHEMA}.books SET buy_url = $1 WHERE id = $2",
                url or None, book_id)
        return done.endswith("1")
    except Exception as e:
        logging.error(f"Ссылка на книгу не сохранена: {e}")
        return False


async def books_with_link():
    """(id, название, ссылка) книг, у которых ссылка уже есть"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT id, text_content, "
                "COALESCE(NULLIF(buy_url, ''), buy_url2) AS buy_url "
                f"FROM {SCHEMA}.books "
                "WHERE COALESCE(buy_url, '') <> '' OR COALESCE(buy_url2, '') <> '' "
                "ORDER BY id")
        return [(r["id"], (r["text_content"] or "").split("\n")[0][:70], r["buy_url"])
                for r in rows]
    except Exception as e:
        logging.error(f"Книги со ссылками недоступны: {e}")
        return []


async def get_book_link_by_id(book_id: int):
    """Ссылка книги по её номеру — так её знает библиотека бота"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetchval(
                f"SELECT buy_url FROM {SCHEMA}.books WHERE id = $1", book_id)
    except Exception as e:
        logging.error(f"Ссылка книги недоступна: {e}")
        return None


async def get_book_links(title: str):
    """Все свои ссылки книги по первой строке — их может быть две"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT buy_url, buy_url2 FROM {SCHEMA}.books "
                "WHERE text_content LIKE $1 LIMIT 1", f"{title[:60]}%")
        if not row:
            return []
        return [u for u in (row["buy_url"], row["buy_url2"]) if u]
    except Exception as e:
        logging.error(f"Ссылки книги недоступны: {e}")
        return []


async def book_links_by_id(book_id: int):
    """(первая ссылка, вторая) книги по номеру"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT buy_url, buy_url2 FROM {SCHEMA}.books WHERE id = $1",
                book_id)
        return (row["buy_url"] or "", row["buy_url2"] or "") if row else ("", "")
    except Exception as e:
        logging.error(f"Ссылки книги недоступны: {e}")
        return "", ""


async def set_book_link_slot(book_id: int, url: str, second: bool) -> bool:
    """Записать ссылку в первую или вторую ячейку"""
    column = "buy_url2" if second else "buy_url"
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            done = await conn.execute(
                f"UPDATE {SCHEMA}.books SET {column} = $1 WHERE id = $2",
                url or None, book_id)
        return done.endswith("1")
    except Exception as e:
        logging.error(f"Ссылка книги не сохранилась: {e}")
        return False


async def books_links_all():
    """(id, название, первая ссылка, вторая) — для прохода по всем книгам"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT id, text_content, buy_url, buy_url2 FROM {SCHEMA}.books "
                "ORDER BY id")
        return [(r["id"], (r["text_content"] or "").split("\n")[0][:70],
                 r["buy_url"] or "", r["buy_url2"] or "") for r in rows]
    except Exception as e:
        logging.error(f"Книги недоступны: {e}")
        return []


async def get_book_link(title: str):
    """Ссылка книги по её первой строке — так её знает публикатор"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetchval(
                f"SELECT buy_url FROM {SCHEMA}.books "
                "WHERE buy_url IS NOT NULL AND text_content LIKE $1 LIMIT 1",
                f"{title[:60]}%")
    except Exception as e:
        logging.error(f"Ссылка книги недоступна: {e}")
        return None


async def books_without_link(category: str = None):
    """(id, название) книг, у которых ссылки ещё нет"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            if category:
                rows = await conn.fetch(
                    f"SELECT id, text_content FROM {SCHEMA}.books "
                    "WHERE category = $1 AND COALESCE(buy_url, '') = '' "
                    "AND COALESCE(buy_url2, '') = '' ORDER BY id", category)
            else:
                rows = await conn.fetch(
                    f"SELECT id, text_content FROM {SCHEMA}.books "
                    "WHERE COALESCE(buy_url, '') = '' "
                    "AND COALESCE(buy_url2, '') = '' ORDER BY id")
        return [(r["id"], (r["text_content"] or "").split("\n")[0][:70]) for r in rows]
    except Exception as e:
        logging.error(f"Книги без ссылок недоступны: {e}")
        return []


async def books_link_stats() -> dict:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT COUNT(*) AS total, "
                f"COUNT(*) FILTER (WHERE COALESCE(buy_url, '') <> '' "
                f"                    OR COALESCE(buy_url2, '') <> '') AS done "
                f"FROM {SCHEMA}.books")
        return dict(row) if row else {"total": 0, "done": 0}
    except Exception as e:
        logging.error(f"Счёт ссылок недоступен: {e}")
        return {"total": 0, "done": 0}


# ---------------------------------------------------------------------
# ТЕННИС: РЕЙТИНГ И ИМЕНА
# ---------------------------------------------------------------------

async def save_ranking(tour: str, rows) -> int:
    """Переписать рейтинг тура целиком. rows: (место, имя, страна)"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    f"DELETE FROM {SCHEMA}.tennis_ranking WHERE tour = $1", tour)
                await conn.executemany(
                    f"INSERT INTO {SCHEMA}.tennis_ranking (tour, place, name, country) "
                    "VALUES ($1, $2, $3, $4)",
                    [(tour, place, name, country) for place, name, country in rows])
        return len(rows)
    except Exception as e:
        logging.error(f"Рейтинг не сохранён: {e}")
        return 0


async def ranking_names(limit: int = 25):
    """Имена из первой сотни мест обоих туров"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT name, country FROM {SCHEMA}.tennis_ranking "
                "WHERE place <= $1", limit)
        return [(r["name"], r["country"]) for r in rows]
    except Exception as e:
        logging.error(f"Рейтинг недоступен: {e}")
        return []


async def ranking_top(tour: str, limit: int = 20):
    """(место, имя) — для показа админу"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT place, name FROM {SCHEMA}.tennis_ranking "
                "WHERE tour = $1 AND place <= $2 ORDER BY place", tour, limit)
        return [(r["place"], r["name"]) for r in rows]
    except Exception as e:
        logging.error(f"Рейтинг недоступен: {e}")
        return []


async def ranking_places(tour: str):
    """(место, имя) по всему сохранённому рейтингу тура.

    Нужна там, где источник табло не отдал место игрока: ESPN
    проставляет curatedRank не всем, и строка про ракетки пропадала
    именно в тех матчах, ради которых она и писалась.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT place, name FROM {SCHEMA}.tennis_ranking "
                "WHERE tour = $1 ORDER BY place", tour)
        return [(r["place"], r["name"]) for r in rows]
    except Exception as e:
        logging.error(f"Рейтинг недоступен: {e}")
        return []


async def ranking_updated():
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetchval(
                f"SELECT MAX(updated_at) FROM {SCHEMA}.tennis_ranking")
    except Exception as e:
        logging.error(f"Дата рейтинга недоступна: {e}")
        return None


async def set_player_name(name_en: str, name_ru: str) -> bool:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"INSERT INTO {SCHEMA}.player_names (name_en, name_ru) "
                "VALUES ($1, $2) ON CONFLICT (name_en) DO UPDATE "
                "SET name_ru = EXCLUDED.name_ru", name_en.strip(), name_ru.strip())
        return True
    except Exception as e:
        logging.error(f"Имя игрока не сохранено: {e}")
        return False


async def player_names():
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT name_en, name_ru FROM {SCHEMA}.player_names")
        return {r["name_en"]: r["name_ru"] for r in rows}
    except Exception as e:
        logging.error(f"Свои имена недоступны: {e}")
        return {}


# ---------------------------------------------------------------------
# КАРТИНЫ
# ---------------------------------------------------------------------

async def add_click(section: str, host: str, title: str):
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"INSERT INTO {SCHEMA}.link_clicks (section, host, title) "
                "VALUES ($1, $2, $3)", section[:40], host[:60], title[:120])
    except Exception as e:
        logging.error(f"Клик не сохранён: {e}")


async def clicks_stats(days: int = 30):
    """(всего, по разделам, по магазинам, топ материалов) за период"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            where = (f"WHERE clicked_at >= NOW() - ($1 || ' days')::interval")
            total = await conn.fetchval(
                f"SELECT COUNT(*) FROM {SCHEMA}.link_clicks {where}", str(days)) or 0
            by_section = await conn.fetch(
                f"SELECT section, COUNT(*) AS n FROM {SCHEMA}.link_clicks {where} "
                "GROUP BY section ORDER BY n DESC LIMIT 8", str(days))
            by_host = await conn.fetch(
                f"SELECT host, COUNT(*) AS n FROM {SCHEMA}.link_clicks {where} "
                "GROUP BY host ORDER BY n DESC LIMIT 8", str(days))
            top = await conn.fetch(
                f"SELECT title, COUNT(*) AS n FROM {SCHEMA}.link_clicks {where} "
                "AND title <> '' GROUP BY title ORDER BY n DESC LIMIT 8", str(days))
        return (total, [(r["section"], r["n"]) for r in by_section],
                [(r["host"], r["n"]) for r in by_host],
                [(r["title"], r["n"]) for r in top])
    except Exception as e:
        logging.error(f"Статистика переходов недоступна: {e}")
        return 0, [], [], []


async def art_add(title: str, photo_file_id: str = None) -> int:
    """Новая работа. Возвращает её номер либо 0."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetchval(
                f"INSERT INTO {SCHEMA}.artworks (title, photo_file_id) "
                "VALUES ($1, $2) RETURNING id", title.strip(), photo_file_id) or 0
    except Exception as e:
        logging.error(f"Работа не сохранена: {e}")
        return 0


async def art_next_unannounced():
    """Работа, которая ещё не выходила в журнал. None — все выходили.

    Берём старейшую: очередь, а не случайный выбор. Случайный однажды
    покажет одну и ту же дважды подряд, и читатель решит, что работ
    всего две.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT * FROM {SCHEMA}.artworks "
                "WHERE announced_at IS NULL "
                "ORDER BY ordering, id LIMIT 1")
        return dict(row) if row else None
    except Exception as e:
        logging.error(f"Очередь работ недоступна: {e}")
        return None


async def ensure_listings_table():
    """Объявления художников — чужие работы на своей полке.

    Отдельно от artworks намеренно. Там свои работы: владелица отвечает
    за каждое слово. Здесь чужие: за слова отвечает тот, кто их написал,
    сделка идёт мимо площадки, и хранить надо совсем другое — согласия,
    контакт продавца, отметку оплаты и маркировку рекламы.

    Смешай их в одной таблице — и однажды чужая работа уйдёт в выдачу
    как своя, с ценой из прайса владелицы.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.art_listings (
            id SERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL,
            username TEXT,
            author TEXT,
            title TEXT,
            size TEXT,
            technique TEXT,
            price BIGINT,
            city TEXT,
            contact TEXT,
            inn TEXT,
            photo_file_id TEXT,
            story TEXT,
            -- Согласия храним вместе с версией текста: доказывать
            -- придётся не «он согласился», а «он согласился вот с
            -- этим». Текст правок не переживает, версия переживает.
            consent_version TEXT,
            consent_at TIMESTAMP,
            paid_at TIMESTAMP,
            erid TEXT,
            status TEXT NOT NULL DEFAULT 'draft',
            channel_msg_id BIGINT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")


async def listing_add(user_id: int, username: str, fields: dict) -> int:
    try:
        await ensure_listings_table()
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetchval(
                f"INSERT INTO {SCHEMA}.art_listings "
                "(user_id, username, author, title, size, technique, price, "
                " city, contact, inn, photo_file_id, story, consent_version, "
                " consent_at, status) "
                "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,"
                "'waiting') RETURNING id",
                user_id, username, fields.get("author"), fields.get("title"),
                fields.get("size"), fields.get("technique"),
                fields.get("price"), fields.get("city"), fields.get("contact"),
                fields.get("inn"), fields.get("photo"), fields.get("story"),
                fields.get("consent_version"), fields.get("consent_at")) or 0
    except Exception as e:
        logging.error(f"Объявление не сохранено: {e}")
        return 0


async def listing_set(listing_id: int, **fields) -> bool:
    allowed = {"status", "paid_at", "erid", "channel_msg_id", "price",
               "contact", "story"}
    pairs = [(k, v) for k, v in fields.items() if k in allowed]
    if not pairs:
        return False
    sets = ", ".join(f"{k} = ${i + 2}" for i, (k, _) in enumerate(pairs))
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            done = await conn.execute(
                f"UPDATE {SCHEMA}.art_listings SET {sets} WHERE id = $1",
                listing_id, *[v for _, v in pairs])
        return done.endswith("1")
    except Exception as e:
        logging.error(f"Объявление не обновлено: {e}")
        return False


async def listing_lead(listing_id: int, user_id: int) -> bool:
    """Записать обращение к автору.

    Считаем нажатия, а не продажи: о продаже площадка не узнаёт — она
    в сделке не участвует. Зато обращение — то единственное, что она
    действительно даёт художнику, и то, что когда-нибудь станет
    предметом отдельной платы.

    Один человек считается один раз: иначе число растёт от того, что
    кто-то потерял переписку, и перестаёт что-либо значить.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(f"""
            CREATE TABLE IF NOT EXISTS {SCHEMA}.art_leads (
                listing_id INTEGER,
                user_id BIGINT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (listing_id, user_id)
            )""")
            await conn.execute(
                f"INSERT INTO {SCHEMA}.art_leads (listing_id, user_id) "
                "VALUES ($1, $2) ON CONFLICT DO NOTHING",
                listing_id, user_id)
        return True
    except Exception as e:
        logging.error(f"Обращение не записано: {e}")
        return False


async def listing_leads(listing_id: int = 0) -> int:
    """Сколько человек просили контакт: по объявлению или всего"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            if listing_id:
                return int(await conn.fetchval(
                    f"SELECT COUNT(*) FROM {SCHEMA}.art_leads "
                    "WHERE listing_id = $1", listing_id) or 0)
            return int(await conn.fetchval(
                f"SELECT COUNT(*) FROM {SCHEMA}.art_leads") or 0)
    except Exception as e:
        logging.error(f"Обращения не сосчитались: {e}")
        return 0


async def listing_get(listing_id: int):
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT * FROM {SCHEMA}.art_listings WHERE id = $1",
                listing_id)
        return dict(row) if row else None
    except Exception as e:
        logging.error(f"Объявление недоступно: {e}")
        return None


async def listing_list(status: str = ""):
    try:
        await ensure_listings_table()
        where = "WHERE status = $1" if status else ""
        args = [status] if status else []
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT * FROM {SCHEMA}.art_listings {where} "
                "ORDER BY created_at DESC LIMIT 50", *args)
        return [dict(r) for r in rows]
    except Exception as e:
        logging.error(f"Объявления недоступны: {e}")
        return []


async def art_sold_count() -> int:
    """Сколько работ уже продано — множитель в расчёте ориентира"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return int(await conn.fetchval(
                f"SELECT COUNT(*) FROM {SCHEMA}.artworks "
                "WHERE status = 'sold'") or 0)
    except Exception as e:
        logging.error(f"Проданные не сосчитались: {e}")
        return 0


async def art_waiting() -> int:
    """Сколько работ ещё не показывали в журнале"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return int(await conn.fetchval(
                f"SELECT COUNT(*) FROM {SCHEMA}.artworks "
                "WHERE announced_at IS NULL") or 0)
    except Exception as e:
        logging.error(f"Очередь работ не сосчиталась: {e}")
        return 0


async def art_set_channel_msg(artwork_id: int, message_id: int) -> bool:
    """Запомнить, из какого поста канала пришла работа.

    Без этого правка поста заводила бы вторую карточку, и канал с
    картинами повторил бы беду альбома — только копиями вместо одного
    поста.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            done = await conn.execute(
                f"UPDATE {SCHEMA}.artworks SET channel_msg_id = $2 "
                "WHERE id = $1", artwork_id, message_id)
        return done.endswith("1")
    except Exception as e:
        logging.error(f"Номер поста работы не сохранён: {e}")
        return False


async def art_by_channel_msg(message_id: int) -> int:
    """Номер работы по номеру поста. Ноль — такой работы нет."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetchval(
                f"SELECT id FROM {SCHEMA}.artworks "
                "WHERE channel_msg_id = $1", message_id) or 0
    except Exception as e:
        logging.error(f"Работа по посту не нашлась: {e}")
        return 0


async def art_set(artwork_id: int, **fields) -> bool:
    """Правка полей работы. Ключи ограничены — чужое сюда не попадёт."""
    allowed = {"title", "year", "technique", "size", "price", "story",
               "photo_file_id", "status", "ordering", "sold_price", "sold_at",
               "announced_at"}
    pairs = [(k, v) for k, v in fields.items() if k in allowed]
    if not pairs:
        return False
    sets = ", ".join(f"{k} = ${i + 2}" for i, (k, _) in enumerate(pairs))
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            done = await conn.execute(
                f"UPDATE {SCHEMA}.artworks SET {sets} WHERE id = $1",
                artwork_id, *[v for _, v in pairs])
        return done.endswith("1")
    except Exception as e:
        logging.error(f"Работа не обновлена: {e}")
        return False


async def art_list(only_available: bool = False):
    """Все работы: свежие сверху, если порядок не задан вручную"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            where = "WHERE status = 'available'" if only_available else ""
            rows = await conn.fetch(
                f"SELECT * FROM {SCHEMA}.artworks {where} "
                "ORDER BY ordering DESC, id DESC")
        return [dict(r) for r in rows]
    except Exception as e:
        logging.error(f"Галерея недоступна: {e}")
        return []


async def art_get(artwork_id: int):
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT * FROM {SCHEMA}.artworks WHERE id = $1", artwork_id)
        return dict(row) if row else None
    except Exception as e:
        logging.error(f"Работа недоступна: {e}")
        return None


async def art_delete(artwork_id: int) -> bool:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            done = await conn.execute(
                f"DELETE FROM {SCHEMA}.artworks WHERE id = $1", artwork_id)
        return done.endswith("1")
    except Exception as e:
        logging.error(f"Работа не удалена: {e}")
        return False


async def art_request(artwork_id: int, user_id: int, username: str,
                      note: str = None) -> int:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetchval(
                f"INSERT INTO {SCHEMA}.art_requests "
                "(artwork_id, user_id, username, note) "
                "VALUES ($1, $2, $3, $4) RETURNING id",
                artwork_id, user_id, username, note) or 0
    except Exception as e:
        logging.error(f"Заявка на работу не сохранена: {e}")
        return 0


async def art_requests(limit: int = 20):
    """Последние заявки с названиями работ"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(f"""
                SELECT r.id, r.user_id, r.username, r.created_at,
                       a.title, a.id AS artwork_id
                FROM {SCHEMA}.art_requests r
                LEFT JOIN {SCHEMA}.artworks a ON a.id = r.artwork_id
                ORDER BY r.created_at DESC LIMIT $1""", limit)
        return [dict(r) for r in rows]
    except Exception as e:
        logging.error(f"Заявки недоступны: {e}")
        return []


async def book_titles(category: str):
    """(id, автор и название) книг полки — для списка, по которому кликают"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT id, text_content FROM {SCHEMA}.books "
                "WHERE category = $1 ORDER BY id", category)
        return [(r["id"], (r["text_content"] or "").split("\n")[0][:60]) for r in rows]
    except Exception as e:
        logging.error(f"Названия книг недоступны: {e}")
        return []


async def search_books(query: str, limit: int = 3):
    """(id, первая строка, ссылка) книг подборки по куску названия.

    Ищем по всему тексту, а не только по названию: читатель помнит книгу
    то по автору, то по теме, и «привычки» должны находить «Атомные
    привычки» так же, как «Клир».
    """
    words = (query or "").strip()
    if len(words) < 3:
        return []
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT id, text_content, buy_url FROM {SCHEMA}.books "
                "WHERE text_content ILIKE $1 ORDER BY id LIMIT $2",
                f"%{words[:60]}%", limit)
        return [(r["id"], (r["text_content"] or "").split("\n")[0][:70],
                 r["buy_url"] or "") for r in rows]
    except Exception as e:
        logging.error(f"Поиск книг не сработал: {e}")
        return []


async def books_all():
    """(id, категория, текст, обложка, номер поста) — для выкладки в канал"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT id, category, text_content, cover_file_id, channel_msg_id "
                f"FROM {SCHEMA}.books ORDER BY category, id")
        return [tuple(r) for r in rows]
    except Exception as e:
        logging.error(f"Книги недоступны: {e}")
        return []


async def set_book_msg(book_id: int, msg_id: int) -> bool:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"UPDATE {SCHEMA}.books SET channel_msg_id = $1 WHERE id = $2",
                msg_id, book_id)
        return True
    except Exception as e:
        logging.error(f"Номер поста книги не сохранён: {e}")
        return False


async def books_without_cover(limit: int = 40):
    """(id, первая строка) книг без обложки"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT id, text_content FROM {SCHEMA}.books "
                "WHERE cover_file_id IS NULL OR cover_file_id = '' ORDER BY id LIMIT $1",
                limit)
        return [(r["id"], (r["text_content"] or "").split("\n")[0][:60]) for r in rows]
    except Exception as e:
        logging.error(f"Книги без обложки недоступны: {e}")
        return []


async def set_book_cover(book_id: int, file_id: str) -> bool:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"UPDATE {SCHEMA}.books SET cover_file_id = $1 WHERE id = $2",
                file_id, book_id)
        return True
    except Exception as e:
        logging.error(f"Обложка не сохранена: {e}")
        return False


async def get_book_by_id(book_id: int):
    """(текст, обложка) книги — для публикации в канал"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT text_content, cover_file_id FROM {SCHEMA}.books WHERE id = $1",
                book_id)
        return (row["text_content"], row["cover_file_id"]) if row else None
    except Exception as e:
        logging.error(f"Книга не читается: {e}")
        return None


BOOK_TRASH_KEY = "book_trash"     # последняя удалённая книга целиком


async def delete_book(book_id: int):
    """Убрать книгу с полки. Возвращает (название, номер поста в канале).

    Удалённую книгу кладём целиком в корзину — со ссылками, обложкой и
    полкой. Промахнуться номером легко, а восстанавливать из файла-списка
    значит потерять и ссылки, и обложку.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"DELETE FROM {SCHEMA}.books WHERE id = $1 "
                "RETURNING category, text_content, cover_file_id, "
                "buy_url, buy_url2, channel_msg_id", book_id)
        if not row:
            return None, None
        await set_setting(BOOK_TRASH_KEY, json.dumps(dict(row), ensure_ascii=False))
        return (row["text_content"] or "").split("\n")[0][:70], row["channel_msg_id"]
    except Exception as e:
        logging.error(f"Книга не удалилась: {e}")
        return None, None


async def restore_book():
    """Вернуть последнюю удалённую книгу. (название) либо None."""
    raw = await get_setting(BOOK_TRASH_KEY)
    if not raw:
        return None
    try:
        book = json.loads(raw)
    except (ValueError, TypeError):
        return None
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"INSERT INTO {SCHEMA}.books "
                "(category, text_content, cover_file_id, buy_url, buy_url2, "
                " channel_msg_id) VALUES ($1, $2, $3, $4, $5, $6)",
                book.get("category"), book.get("text_content"),
                book.get("cover_file_id"), book.get("buy_url"),
                book.get("buy_url2"), book.get("channel_msg_id"))
        await set_setting(BOOK_TRASH_KEY, "")
        return (book.get("text_content") or "").split("\n")[0][:70]
    except Exception as e:
        logging.error(f"Книга не вернулась: {e}")
        return None


async def add_book(category: str, text_content: str, cover_file_id: str):
    """Сохраняет новую книгу (добавляется автоматически при публикации в канале)"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"INSERT INTO {SCHEMA}.books (category, text_content, cover_file_id) VALUES ($1, $2, $3)",
                category, text_content, cover_file_id
            )
    except Exception as e:
        logging.error(f"БД недоступна, книга из канала не сохранена: {e}")


# --- ФУНКЦИИ ДЛЯ ГОЛОВОЛОМОК (банк задач + статистика) ---

async def add_puzzle(source_poll_id, question, options, correct_option_id, explanation=None) -> str:
    """Сохраняет задачу в банк. Возвращает 'added', 'duplicate' или 'error'.

    options — список строк с вариантами ответа, хранится как JSON.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            inserted = await conn.fetchval(
                f"INSERT INTO {SCHEMA}.puzzles "
                "(source_poll_id, question, options, correct_option_id, explanation) "
                "VALUES ($1, $2, $3, $4, $5) "
                "ON CONFLICT (source_poll_id) DO NOTHING RETURNING id",
                source_poll_id, question, json.dumps(options, ensure_ascii=False),
                correct_option_id, explanation
            )
        return "added" if inserted else "duplicate"
    except Exception as e:
        logging.error(f"БД недоступна при сохранении головоломки: {e}")
        return "error"


async def get_all_puzzles():
    """Весь банк задач. Перемешиванием занимается вызывающий код."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT id, question, options, correct_option_id, explanation "
                f"FROM {SCHEMA}.puzzles ORDER BY id"
            )
        return [
            {
                "id": r["id"],
                "question": r["question"],
                "options": json.loads(r["options"]),
                "correct_option_id": r["correct_option_id"],
                "explanation": r["explanation"],
            }
            for r in rows
        ]
    except Exception as e:
        logging.error(f"БД недоступна при чтении банка головоломок: {e}")
        return []


async def count_puzzles() -> int:
    """Сколько задач в банке — нужно админу при импорте"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetchval(f"SELECT COUNT(*) FROM {SCHEMA}.puzzles") or 0
    except Exception as e:
        logging.error(f"БД недоступна при подсчёте головоломок: {e}")
        return 0


async def set_puzzle_answer(puzzle_id: int, index: int) -> bool:
    """Поправить верный вариант задачи — по номеру с нуля"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"UPDATE {SCHEMA}.puzzles SET correct_option_id = $2 "
                "WHERE id = $1", puzzle_id, index)
        return True
    except Exception as e:
        logging.error(f"Верный ответ не записался: {e}")
        return False


async def save_puzzle_answer(user_id: int, puzzle_id: int, is_correct: bool,
                             choice: int = None):
    """Фиксирует один ответ пользователя"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"INSERT INTO {SCHEMA}.puzzle_answers "
                "(user_id, puzzle_id, is_correct, choice) "
                "VALUES ($1, $2, $3, $4)",
                user_id, puzzle_id, is_correct, choice
            )
    except Exception as e:
        logging.error(f"БД недоступна при записи ответа на головоломку: {e}")


# ---------------------------------------------------------------------
# ЗАДАЧА ДНЯ В КАНАЛЕ
# ---------------------------------------------------------------------

async def mark_puzzle_published(puzzle_id: int, chat_id: int, message_id: int):
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"INSERT INTO {SCHEMA}.puzzle_posts (puzzle_id, chat_id, message_id) "
                "VALUES ($1, $2, $3)", puzzle_id, chat_id, message_id)
    except Exception as e:
        logging.error(f"БД недоступна при отметке задачи дня: {e}")


async def published_puzzle_ids() -> set:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT DISTINCT puzzle_id FROM {SCHEMA}.puzzle_posts")
        return {r["puzzle_id"] for r in rows}
    except Exception as e:
        logging.error(f"БД недоступна при чтении вышедших задач: {e}")
        return set()


async def oldest_published_puzzle():
    """Задача, которая выходила давнее всех — её и повторяем"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetchval(
                f"SELECT puzzle_id FROM {SCHEMA}.puzzle_posts "
                "GROUP BY puzzle_id ORDER BY MAX(published_at) LIMIT 1")
    except Exception as e:
        logging.error(f"БД недоступна при поиске давней задачи: {e}")
        return None


async def puzzle_answer_of(user_id: int, puzzle_id: int):
    """1, если человек уже отвечал на эту задачу, иначе None"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetchval(
                f"SELECT 1 FROM {SCHEMA}.puzzle_answers "
                "WHERE user_id = $1 AND puzzle_id = $2 LIMIT 1",
                user_id, puzzle_id)
    except Exception as e:
        logging.error(f"БД недоступна при проверке ответа: {e}")
        return None


async def puzzle_choice_counts(puzzle_id: int) -> dict:
    """Сколько человек выбрало каждый вариант — для счётчика на кнопке"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT choice, COUNT(*) AS n FROM {SCHEMA}.puzzle_answers "
                "WHERE puzzle_id = $1 AND choice IS NOT NULL GROUP BY choice",
                puzzle_id)
        return {r["choice"]: r["n"] for r in rows}
    except Exception as e:
        logging.error(f"БД недоступна при счёте вариантов: {e}")
        return {}


async def last_puzzle_result():
    """Итог последней вышедшей задачи: сколько ответов и сколько верных"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(f"""
                SELECT p.puzzle_id,
                       COUNT(a.id) AS answers,
                       COUNT(a.id) FILTER (WHERE a.is_correct) AS correct
                FROM {SCHEMA}.puzzle_posts p
                LEFT JOIN {SCHEMA}.puzzle_answers a
                       ON a.puzzle_id = p.puzzle_id
                      AND a.answered_at >= p.published_at
                GROUP BY p.id, p.puzzle_id
                ORDER BY p.published_at DESC LIMIT 1""")
        return dict(row) if row else None
    except Exception as e:
        logging.error(f"БД недоступна при чтении итога задачи: {e}")
        return None


async def puzzle_channel_stats(limit: int = 12):
    """По каждой вышедшей задаче: вопрос, дата, ответы, верные"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(f"""
                SELECT p.published_at, q.question,
                       COUNT(a.id) AS answers,
                       COUNT(a.id) FILTER (WHERE a.is_correct) AS correct
                FROM {SCHEMA}.puzzle_posts p
                JOIN {SCHEMA}.puzzles q ON q.id = p.puzzle_id
                LEFT JOIN {SCHEMA}.puzzle_answers a
                       ON a.puzzle_id = p.puzzle_id
                      AND a.answered_at >= p.published_at
                GROUP BY p.id, p.published_at, q.question
                ORDER BY p.published_at DESC LIMIT $1""", limit)
        return [dict(r) for r in rows]
    except Exception as e:
        logging.error(f"БД недоступна при статистике задач: {e}")
        return []


async def puzzle_people() -> dict:
    """Сколько всего людей отвечало и сколько возвращалось не раз"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(f"""
                SELECT COUNT(*) AS people,
                       COUNT(*) FILTER (WHERE n > 1) AS repeat
                FROM (SELECT user_id, COUNT(DISTINCT puzzle_id) AS n
                      FROM {SCHEMA}.puzzle_answers GROUP BY user_id) t""")
        return dict(row) if row else {"people": 0, "repeat": 0}
    except Exception as e:
        logging.error(f"БД недоступна при подсчёте участников: {e}")
        return {"people": 0, "repeat": 0}


async def save_puzzle_round(user_id: int, total: int, correct: int):
    """Фиксирует завершённое прохождение целиком"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"INSERT INTO {SCHEMA}.puzzle_rounds (user_id, total, correct) VALUES ($1, $2, $3)",
                user_id, total, correct
            )
    except Exception as e:
        logging.error(f"БД недоступна при записи итога раунда: {e}")


async def get_puzzle_stats(user_id: int) -> dict:
    """Сводная статистика пользователя по головоломкам"""
    empty = {
        "rounds": 0, "best_correct": 0, "best_total": 0, "best_pct": 0.0,
        "avg_pct": 0.0, "answers": 0, "answers_correct": 0, "accuracy": 0.0,
        "last_correct": 0, "last_total": 0,
    }
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rounds = await conn.fetch(
                f"SELECT total, correct FROM {SCHEMA}.puzzle_rounds "
                "WHERE user_id = $1 ORDER BY finished_at DESC",
                user_id
            )
            ans = await conn.fetchrow(
                f"SELECT COUNT(*) AS n, COUNT(*) FILTER (WHERE is_correct) AS ok "
                f"FROM {SCHEMA}.puzzle_answers WHERE user_id = $1",
                user_id
            )
    except Exception as e:
        logging.error(f"БД недоступна при чтении статистики головоломок: {e}")
        return empty

    if not rounds:
        return empty

    scored = [(r["correct"], r["total"]) for r in rounds if r["total"]]
    if not scored:
        return empty

    percents = [c / t * 100 for c, t in scored]
    best_correct, best_total = max(scored, key=lambda ct: ct[0] / ct[1])
    total_answers = (ans["n"] if ans else 0) or 0
    total_ok = (ans["ok"] if ans else 0) or 0

    return {
        "rounds": len(scored),
        "best_correct": best_correct,
        "best_total": best_total,
        "best_pct": best_correct / best_total * 100,
        "avg_pct": sum(percents) / len(percents),
        "answers": total_answers,
        "answers_correct": total_ok,
        "accuracy": (total_ok / total_answers * 100) if total_answers else 0.0,
        "last_correct": scored[0][0],
        "last_total": scored[0][1],
    }


# --- ЛЕГАСИ: СТАРЫЙ ДВИЖОК КВИЗОВ ЧЕРЕЗ ПЕРЕСЫЛКУ ИЗ КАНАЛА ---

async def get_next_unsolved_quiz(user_id: int):
    """Возвращает (poll_id, message_id) следующей нерешённой пользователем головоломки, либо None"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT poll_id, message_id FROM {SCHEMA}.quizzes "
                f"WHERE poll_id NOT IN (SELECT poll_id FROM {SCHEMA}.user_answers WHERE user_id = $1) "
                "ORDER BY message_id ASC LIMIT 1",
                user_id
            )
        return (row["poll_id"], row["message_id"]) if row else None
    except Exception as e:
        logging.error(f"БД недоступна при чтении головоломок: {e}")
        return None


# --- ОБЩИЙ КАЛЕНДАРЬ ---
#
# Здесь только чтение и запись строк; разворачивание серии в отдельные даты
# и поиск пересечений живут в planner.py — это правила показа, а не хранения.

async def plan_add(space_id: int, title: str, description: str, starts_at,
                   duration_min: int, repeat_rule: str, repeat_until,
                   user_id: int, user_name: str):
    """Заводит событие в конкретном календаре и возвращает его номер"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetchval(
                f"INSERT INTO {SCHEMA}.plan_events "
                "(space_id, title, description, starts_at, duration_min, repeat_rule, "
                " repeat_until, created_by, created_by_name) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) RETURNING id",
                space_id, title, description or "", starts_at, duration_min,
                repeat_rule, repeat_until, user_id, user_name
            )
    except Exception as e:
        logging.error(f"Не удалось записать событие календаря: {e}")
        return None


async def plan_event(event_id: int):
    """Одно событие целиком, вместе с правилом повтора"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetchrow(
                f"SELECT * FROM {SCHEMA}.plan_events WHERE id = $1", event_id)
    except Exception as e:
        logging.error(f"БД недоступна при чтении события {event_id}: {e}")
        return None


async def plan_range(space_id: int, date_from, date_to):
    """События, которые МОГУТ попасть в диапазон дат.

    Разовое событие отбираем по своей дате, серию — по пересечению её окна
    жизни с диапазоном. Точные даты вхождений считает planner: серия «каждый
    вторник» пересекает любой месяц, но приходится в нём далеко не на все дни.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetch(
                f"SELECT * FROM {SCHEMA}.plan_events "
                "WHERE space_id = $3 AND NOT cancelled AND ("
                "  (repeat_rule IS NULL AND starts_at::date BETWEEN $1 AND $2)"
                "  OR (repeat_rule IS NOT NULL AND starts_at::date <= $2"
                "      AND (repeat_until IS NULL OR repeat_until >= $1))"
                ") ORDER BY starts_at",
                date_from, date_to, space_id
            )
    except Exception as e:
        logging.error(f"БД недоступна при чтении календаря: {e}")
        return []


async def plan_overrides(event_ids: list):
    """Переносы и отмены отдельных вхождений перечисленных серий"""
    if not event_ids:
        return []
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetch(
                f"SELECT * FROM {SCHEMA}.plan_overrides WHERE event_id = ANY($1::int[])",
                list(event_ids)
            )
    except Exception as e:
        logging.error(f"БД недоступна при чтении переносов календаря: {e}")
        return []


async def plan_set_override(event_id: int, occur_date, moved_to,
                            duration_min: int, user_id: int) -> bool:
    """Переносит (moved_to задан) или отменяет (moved_to = None) одно вхождение"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"INSERT INTO {SCHEMA}.plan_overrides "
                "(event_id, occur_date, moved_to, duration_min, changed_by, changed_at) "
                "VALUES ($1, $2, $3, $4, $5, CURRENT_TIMESTAMP) "
                "ON CONFLICT (event_id, occur_date) DO UPDATE SET "
                "moved_to = EXCLUDED.moved_to, duration_min = EXCLUDED.duration_min, "
                "changed_by = EXCLUDED.changed_by, changed_at = CURRENT_TIMESTAMP",
                event_id, occur_date, moved_to, duration_min, user_id
            )
        return True
    except Exception as e:
        logging.error(f"Не удалось изменить вхождение {event_id}/{occur_date}: {e}")
        return False


async def plan_cancel(event_id: int) -> bool:
    """Отменяет событие целиком (серию — со всеми будущими вхождениями).

    Строку не удаляем: карточка отменённого занятия ещё может понадобиться,
    чтобы понять, кто и что убрал из общего расписания.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            done = await conn.execute(
                f"UPDATE {SCHEMA}.plan_events SET cancelled = TRUE WHERE id = $1", event_id)
        return done.endswith("1")
    except Exception as e:
        logging.error(f"Не удалось отменить событие {event_id}: {e}")
        return False


async def plan_reschedule(event_id: int, new_start, duration_min: int = None) -> bool:
    """Двигает событие целиком: разовое — насовсем, серию — вместе с правилом"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            done = await conn.execute(
                f"UPDATE {SCHEMA}.plan_events SET starts_at = $2, "
                "duration_min = COALESCE($3, duration_min) WHERE id = $1",
                event_id, new_start, duration_min
            )
        return done.endswith("1")
    except Exception as e:
        logging.error(f"Не удалось перенести событие {event_id}: {e}")
        return False


async def plan_set_description(event_id: int, text: str) -> bool:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            done = await conn.execute(
                f"UPDATE {SCHEMA}.plan_events SET description = $2 WHERE id = $1",
                event_id, text or ""
            )
        return done.endswith("1")
    except Exception as e:
        logging.error(f"Не удалось изменить описание события {event_id}: {e}")
        return False


# --- КАЛЕНДАРИ: ВЛАДЕЛЬЦЫ, УЧАСТНИКИ, ПОДПИСКА ---
#
# Владелец бота видит только эти строки: кто ведёт календарь, сколько в нём
# людей и до какого числа оплачено. Событий чужой семьи он не читает — ни одна
# функция ниже не возвращает содержимое plan_events.

async def plan_space_create(title: str, owner_id: int, owner_name: str,
                            invite_code: str, paid_until):
    """Заводит календарь и сразу вписывает владельца в участники"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                space_id = await conn.fetchval(
                    f"INSERT INTO {SCHEMA}.plan_spaces "
                    "(title, owner_id, owner_name, invite_code, paid_until) "
                    "VALUES ($1, $2, $3, $4, $5) RETURNING id",
                    title, owner_id, owner_name, invite_code, paid_until)
                # owner_id = 0 — календарь ещё не передан: его заберёт первый,
                # кто откроет ссылку. Записывать «участника с номером ноль» нельзя.
                if owner_id:
                    await conn.execute(
                        f"INSERT INTO {SCHEMA}.plan_members "
                        "(space_id, user_id, user_name, role) VALUES ($1, $2, $3, 'owner') "
                        "ON CONFLICT (space_id, user_id) DO NOTHING",
                        space_id, owner_id, owner_name)
        return space_id
    except Exception as e:
        logging.error(f"Не удалось создать календарь: {e}")
        return None


async def plan_space(space_id: int):
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetchrow(
                f"SELECT * FROM {SCHEMA}.plan_spaces WHERE id = $1", space_id)
    except Exception as e:
        logging.error(f"БД недоступна при чтении календаря {space_id}: {e}")
        return None


async def plan_space_by_code(code: str):
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetchrow(
                f"SELECT * FROM {SCHEMA}.plan_spaces "
                "WHERE invite_code = $1 AND NOT closed", code)
    except Exception as e:
        logging.error(f"БД недоступна при поиске календаря по коду: {e}")
        return None


async def plan_user_spaces(user_id: int):
    """Календари, в которых человек состоит, с его ролью в каждом"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetch(
                f"SELECT s.*, m.role FROM {SCHEMA}.plan_members m "
                f"JOIN {SCHEMA}.plan_spaces s ON s.id = m.space_id "
                "WHERE m.user_id = $1 AND NOT s.closed ORDER BY s.id",
                user_id)
    except Exception as e:
        logging.error(f"БД недоступна при чтении календарей участника: {e}")
        return []


async def plan_member(space_id: int, user_id: int):
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetchrow(
                f"SELECT * FROM {SCHEMA}.plan_members "
                "WHERE space_id = $1 AND user_id = $2", space_id, user_id)
    except Exception as e:
        logging.error(f"БД недоступна при проверке участника: {e}")
        return None


async def plan_member_add(space_id: int, user_id: int, user_name: str,
                          role: str = "member") -> bool:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                f"INSERT INTO {SCHEMA}.plan_members (space_id, user_id, user_name, role) "
                "VALUES ($1, $2, $3, $4) ON CONFLICT (space_id, user_id) "
                "DO UPDATE SET user_name = EXCLUDED.user_name",
                space_id, user_id, user_name, role)
        return True
    except Exception as e:
        logging.error(f"Не удалось добавить участника в календарь {space_id}: {e}")
        return False


async def plan_member_drop(space_id: int, user_id: int) -> bool:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            gone = await conn.execute(
                f"DELETE FROM {SCHEMA}.plan_members "
                "WHERE space_id = $1 AND user_id = $2 AND role <> 'owner'",
                space_id, user_id)
        return gone.endswith("1")
    except Exception as e:
        logging.error(f"Не удалось убрать участника из календаря {space_id}: {e}")
        return False


async def plan_members_of(space_id: int):
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetch(
                f"SELECT * FROM {SCHEMA}.plan_members WHERE space_id = $1 "
                "ORDER BY role DESC, joined_at", space_id)
    except Exception as e:
        logging.error(f"БД недоступна при чтении участников: {e}")
        return []


async def plan_space_extend(space_id: int, paid_until) -> bool:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            done = await conn.execute(
                f"UPDATE {SCHEMA}.plan_spaces SET paid_until = $2 WHERE id = $1",
                space_id, paid_until)
        return done.endswith("1")
    except Exception as e:
        logging.error(f"Не удалось продлить подписку календаря {space_id}: {e}")
        return False


async def plan_space_close(space_id: int, closed: bool = True) -> bool:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            done = await conn.execute(
                f"UPDATE {SCHEMA}.plan_spaces SET closed = $2 WHERE id = $1",
                space_id, closed)
        return done.endswith("1")
    except Exception as e:
        logging.error(f"Не удалось закрыть календарь {space_id}: {e}")
        return False


async def plan_spaces_overview():
    """Витрина для владельца бота: кто, сколько людей, до какого числа оплачено.

    Событий здесь нет намеренно: тексты, описания и время чужих встреч
    владельцу бота не показываются нигде. Только количество — по нему видно,
    живой календарь или заброшенный.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetch(
                f"SELECT s.id, s.title, s.owner_id, s.owner_name, s.paid_until, "
                "       s.closed, s.created_at, "
                f"       (SELECT COUNT(*) FROM {SCHEMA}.plan_members m WHERE m.space_id = s.id) AS people, "
                f"       (SELECT COUNT(*) FROM {SCHEMA}.plan_events e "
                "         WHERE e.space_id = s.id AND NOT e.cancelled) AS events, "
                f"       (SELECT MAX(e.created_at) FROM {SCHEMA}.plan_events e "
                "         WHERE e.space_id = s.id) AS last_write "
                f"FROM {SCHEMA}.plan_spaces s ORDER BY s.id")
    except Exception as e:
        logging.error(f"БД недоступна при чтении списка календарей: {e}")
        return []


async def plan_space_claim(space_id: int, user_id: int, user_name: str) -> bool:
    """Первый, кто открыл ссылку на непереданный календарь, становится админом.

    Условие owner_id = 0 стоит в самом UPDATE: если ссылку одновременно откроют
    двое, календарь достанется одному, а не последнему записавшему.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                done = await conn.execute(
                    f"UPDATE {SCHEMA}.plan_spaces SET owner_id = $2, owner_name = $3 "
                    "WHERE id = $1 AND owner_id = 0", space_id, user_id, user_name)
                if not done.endswith("1"):
                    return False
                await conn.execute(
                    f"INSERT INTO {SCHEMA}.plan_members (space_id, user_id, user_name, role) "
                    "VALUES ($1, $2, $3, 'owner') ON CONFLICT (space_id, user_id) "
                    "DO UPDATE SET role = 'owner', user_name = EXCLUDED.user_name",
                    space_id, user_id, user_name)
        return True
    except Exception as e:
        logging.error(f"Не удалось передать календарь {space_id}: {e}")
        return False


async def plan_space_recode(space_id: int, code: str) -> bool:
    """Новый код приглашения: старая ссылка после этого никого не пускает"""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            done = await conn.execute(
                f"UPDATE {SCHEMA}.plan_spaces SET invite_code = $2 WHERE id = $1",
                space_id, code)
        return done.endswith("1")
    except Exception as e:
        logging.error(f"Не удалось сменить код приглашения {space_id}: {e}")
        return False


# ---------------------------------------------------------------------
# ОБЩИЙ ДОСТУП К МАТЕРИАЛАМ РАЗДЕЛОВ
# ---------------------------------------------------------------------
#
# Разделы живут в четырёх таблицах, и до сих пор к каждой ходили своим
# путём: правка книги не умела того, что умела правка путешествия, и
# наоборот. Чинить и дополнять приходилось четыре раза, а на деле
# чинили один — тот, о котором вспомнили.
#
# Поэтому одна дверь. Имена таблиц и колонок берутся из этого словаря и
# ниоткуда больше: подстановка имени в запрос безопасна ровно до тех
# пор, пока имя не приходит снаружи.

CONTENT = {
    "genetics": {"table": "articles", "text": "text_content",
                 "photo": "photo_file_id", "scope": "section = 'genetics'",
                 "name": "🧬 Генетика"},
    "recipes": {"table": "recipes", "text": "text_content",
                "photo": "photo_file_id", "scope": "", "name": "🍳 Кулинария"},
    "books": {"table": "books", "text": "text_content",
              "photo": "cover_file_id", "scope": "", "name": "📚 Книги"},
    "travel": {"table": "travel_places", "text": "text_content",
               "photo": "photo_file_id", "scope": "",
               "name": "🌍 Путешествия"},
}


def _content_meta(section: str):
    meta = CONTENT.get(section)
    if not meta:
        raise ValueError(f"неизвестный раздел: {section}")
    return meta


async def content_list(section: str, page: int = 0, per_page: int = 8):
    """[(id, первая строка)] материалов раздела и сколько всего.

    Первая строка, а не отдельное поле «название»: у книг и рецептов
    названия как колонки нет вовсе, а первая строка есть везде и именно
    она видна читателю.
    """
    meta = _content_meta(section)
    where = f"WHERE {meta['scope']}" if meta["scope"] else ""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            total = int(await conn.fetchval(
                f"SELECT COUNT(*) FROM {SCHEMA}.{meta['table']} {where}") or 0)
            rows = await conn.fetch(
                f"SELECT id, {meta['text']} AS body "
                f"FROM {SCHEMA}.{meta['table']} {where} "
                f"ORDER BY id DESC LIMIT $1 OFFSET $2",
                per_page, page * per_page)
        out = []
        for r in rows:
            head = ((r["body"] or "").strip().split("\n") or [""])[0]
            out.append((r["id"], head[:60] or "без текста"))
        return out, total
    except Exception as e:
        logging.error(f"Список материалов недоступен: {e}")
        return [], 0


async def content_get(section: str, item_id: int):
    """(текст, фото) материала либо None"""
    meta = _content_meta(section)
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT {meta['text']} AS body, {meta['photo']} AS photo "
                f"FROM {SCHEMA}.{meta['table']} WHERE id = $1", item_id)
        return (row["body"], row["photo"]) if row else None
    except Exception as e:
        logging.error(f"Материал недоступен: {e}")
        return None


async def content_set(section: str, item_id: int, text: str = None,
                      photo: str = None) -> bool:
    """Правка текста или фотографии. Что не передали — не трогаем."""
    meta = _content_meta(section)
    sets, args = [], []
    if text is not None:
        sets.append(f"{meta['text']} = ${len(args) + 2}")
        args.append(text)
    if photo is not None:
        sets.append(f"{meta['photo']} = ${len(args) + 2}")
        args.append(photo)
    if not sets:
        return False
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            done = await conn.execute(
                f"UPDATE {SCHEMA}.{meta['table']} SET {', '.join(sets)} "
                f"WHERE id = $1", item_id, *args)
        return done.endswith("1")
    except Exception as e:
        logging.error(f"Материал не поправился: {e}")
        return False


async def content_delete(section: str, item_id: int) -> bool:
    meta = _content_meta(section)
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            done = await conn.execute(
                f"DELETE FROM {SCHEMA}.{meta['table']} WHERE id = $1", item_id)
        return done.endswith("1")
    except Exception as e:
        logging.error(f"Материал не удалился: {e}")
        return False


# =====================================================================
# КОНКУРС: КТО ПРИВЁЛ БОЛЬШЕ ПОДПИСЧИКОВ
# =====================================================================
#
# Две таблицы, и разделены они намеренно.
#
# В konkurs_members — те, кто сам нажал «участвую»: они знают, что их
# имя попадёт в таблицу, и согласились на это. Отсюда берётся всё, что
# видно людям.
#
# В konkurs_invites — приглашённые. Про них не хранится ничего, кроме
# номера: ни имени, ни ссылки на профиль. Гость никуда не записывался и
# показываться в таблицах не должен; номер нужен ровно затем, чтобы при
# выходе из канала снять балл тому, кто его привёл. После конкурса эта
# таблица чистится целиком.

async def ensure_konkurs_tables():
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.konkurs_members (
            user_id BIGINT PRIMARY KEY,
            name TEXT,
            icon TEXT,
            link TEXT,
            link_name TEXT,
            phone TEXT,
            blocked BOOLEAN DEFAULT FALSE,
            winner BOOLEAN DEFAULT FALSE,
            joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.konkurs_invites (
            guest_id BIGINT PRIMARY KEY,
            host_id BIGINT NOT NULL,
            at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            left_at TIMESTAMP
        )""")
        await conn.execute(
            f"CREATE INDEX IF NOT EXISTS konkurs_invites_host "
            f"ON {SCHEMA}.konkurs_invites (host_id)")


async def konkurs_join(user_id: int, name: str, icon: str,
                       link: str, link_name: str) -> None:
    """Записать участника. Повторное нажатие ссылку не меняет."""
    await ensure_konkurs_tables()
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(f"""
            INSERT INTO {SCHEMA}.konkurs_members
                (user_id, name, icon, link, link_name)
            VALUES ($1, $2, $3, $4, $5)
            ON CONFLICT (user_id) DO UPDATE SET name = EXCLUDED.name
        """, user_id, name, icon, link, link_name)


async def konkurs_member(user_id: int):
    await ensure_konkurs_tables()
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"SELECT * FROM {SCHEMA}.konkurs_members WHERE user_id = $1",
            user_id)
    return dict(row) if row else None


async def konkurs_by_link(link_name: str):
    """Участник, которому принадлежит пригласительная ссылка"""
    await ensure_konkurs_tables()
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"SELECT * FROM {SCHEMA}.konkurs_members WHERE link_name = $1",
            link_name)
    return dict(row) if row else None


async def konkurs_table(limit: int = 100) -> list:
    """[(место в порядке убывания)] со счётом. Ушедшие гости не считаются."""
    await ensure_konkurs_tables()
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(f"""
            SELECT m.user_id, m.name, m.icon, m.blocked, m.winner,
                   COUNT(i.guest_id) FILTER (WHERE i.left_at IS NULL) AS score
            FROM {SCHEMA}.konkurs_members m
            LEFT JOIN {SCHEMA}.konkurs_invites i ON i.host_id = m.user_id
            GROUP BY m.user_id
            ORDER BY score DESC, m.joined_at
            LIMIT $1
        """, limit)
    return [dict(r) for r in rows]


async def konkurs_guest_join(guest_id: int, host_id: int) -> bool:
    """Гость пришёл по ссылке участника. False — если он уже чей-то.

    Первый пригласивший остаётся навсегда. Иначе вышедшего и вернувшегося
    по другой ссылке человека можно передавать между участниками, и
    выиграет не тот, кто звал людей, а тот, кто договорился.
    """
    if guest_id == host_id:
        return False
    await ensure_konkurs_tables()
    pool = await get_pool()
    async with pool.acquire() as conn:
        # Псевдоним обязателен: в ON CONFLICT ... WHERE на таблицу нельзя
        # сослаться по схеме, только по имени или псевдониму.
        done = await conn.execute(f"""
            INSERT INTO {SCHEMA}.konkurs_invites AS inv (guest_id, host_id)
            VALUES ($1, $2)
            ON CONFLICT (guest_id) DO UPDATE
                SET left_at = NULL
                WHERE inv.host_id = $2
        """, guest_id, host_id)
    return done.endswith("1")


async def konkurs_guest_left(guest_id: int):
    """Гость вышел из канала. Возвращает того, у кого убавился балл."""
    await ensure_konkurs_tables()
    pool = await get_pool()
    async with pool.acquire() as conn:
        return await conn.fetchval(f"""
            UPDATE {SCHEMA}.konkurs_invites
            SET left_at = CURRENT_TIMESTAMP
            WHERE guest_id = $1 AND left_at IS NULL
            RETURNING host_id
        """, guest_id)


async def konkurs_flag(user_id: int, field: str, value: bool) -> bool:
    """Снять с конкурса или отметить победителем"""
    if field not in ("blocked", "winner"):
        return False
    await ensure_konkurs_tables()
    pool = await get_pool()
    async with pool.acquire() as conn:
        done = await conn.execute(
            f"UPDATE {SCHEMA}.konkurs_members SET {field} = $2 "
            f"WHERE user_id = $1", user_id, value)
    return done.endswith("1")


async def konkurs_set_phone(user_id: int, phone: str) -> bool:
    """Телефон победителя — только тот, что человек отдал сам кнопкой"""
    await ensure_konkurs_tables()
    pool = await get_pool()
    async with pool.acquire() as conn:
        done = await conn.execute(
            f"UPDATE {SCHEMA}.konkurs_members SET phone = $2 "
            f"WHERE user_id = $1", user_id, phone)
    return done.endswith("1")


async def konkurs_counts() -> tuple:
    """(участников, приведено сейчас)"""
    await ensure_konkurs_tables()
    pool = await get_pool()
    async with pool.acquire() as conn:
        people = await conn.fetchval(
            f"SELECT COUNT(*) FROM {SCHEMA}.konkurs_members")
        guests = await conn.fetchval(
            f"SELECT COUNT(*) FROM {SCHEMA}.konkurs_invites "
            "WHERE left_at IS NULL")
    return int(people or 0), int(guests or 0)


async def konkurs_forget_guests() -> int:
    """Стереть приглашённых. Делается после раздачи призов.

    Счёт к этому моменту уже сыгран, а номера людей, которые ни на что
    не подписывались, хранить дальше незачем.
    """
    await ensure_konkurs_tables()
    pool = await get_pool()
    async with pool.acquire() as conn:
        gone = await conn.fetchval(
            f"SELECT COUNT(*) FROM {SCHEMA}.konkurs_invites")
        await conn.execute(f"TRUNCATE {SCHEMA}.konkurs_invites")
    return int(gone or 0)


# =====================================================================
# ГРАФИК ПЛАТЕЖЕЙ: ПОДПИСКИ, ХОСТИНГ, ДОМЕНЫ
# =====================================================================
#
# Списания за хостинг и подписки приходят по одному, в разные дни, в
# разных валютах, и каждое по отдельности кажется мелким. Вместе они и
# есть вся стоимость дела, а увидеть её можно только списком.
#
# Храним день платежа, а не точную дату: у подписок он один и тот же
# каждый месяц, а календарь на год вперёд пришлось бы вести руками.

async def ensure_bills_table():
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.bills (
            id SERIAL PRIMARY KEY,
            title TEXT NOT NULL,
            amount NUMERIC(12, 2) NOT NULL DEFAULT 0,
            currency TEXT NOT NULL DEFAULT 'USD',
            period TEXT NOT NULL DEFAULT 'month',   -- month | year
            day INTEGER NOT NULL DEFAULT 1,         -- число месяца
            month INTEGER,                          -- для годовых: месяц
            note TEXT,
            active BOOLEAN DEFAULT TRUE,
            notified_on DATE,                       -- за какой день уже предупредили
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")


async def bill_add(title: str, amount: float, currency: str, period: str,
                   day: int, month=None, note: str = "") -> int:
    await ensure_bills_table()
    pool = await get_pool()
    async with pool.acquire() as conn:
        return await conn.fetchval(f"""
            INSERT INTO {SCHEMA}.bills
                (title, amount, currency, period, day, month, note)
            VALUES ($1, $2, $3, $4, $5, $6, $7) RETURNING id
        """, title[:80], amount, (currency or "USD").upper()[:4],
            period, max(1, min(28, int(day))), month, note[:200])


async def bills_all(only_active: bool = True) -> list:
    await ensure_bills_table()
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"SELECT * FROM {SCHEMA}.bills "
            + ("WHERE active " if only_active else "")
            + "ORDER BY day, id")
    return [dict(r) for r in rows]


async def bill_one(bill_id: int):
    await ensure_bills_table()
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"SELECT * FROM {SCHEMA}.bills WHERE id = $1", bill_id)
    return dict(row) if row else None


async def bill_update(bill_id: int, **fields) -> bool:
    allowed = ("title", "amount", "currency", "period", "day", "month",
               "note", "active", "notified_on")
    sets, args = [], []
    for key, value in fields.items():
        if key in allowed:
            sets.append(f"{key} = ${len(args) + 2}")
            args.append(value)
    if not sets:
        return False
    await ensure_bills_table()
    pool = await get_pool()
    async with pool.acquire() as conn:
        done = await conn.execute(
            f"UPDATE {SCHEMA}.bills SET {', '.join(sets)} WHERE id = $1",
            bill_id, *args)
    return done.endswith("1")


async def bill_delete(bill_id: int) -> bool:
    await ensure_bills_table()
    pool = await get_pool()
    async with pool.acquire() as conn:
        done = await conn.execute(
            f"DELETE FROM {SCHEMA}.bills WHERE id = $1", bill_id)
    return done.endswith("1")


# =====================================================================
# ПОСТЫ С ДАТОЙ: НАПИСАНО СЕГОДНЯ, ВЫЙДЕТ В НАЗНАЧЕННЫЙ ЧАС
# =====================================================================
#
# Всё остальное в боте публикуется либо по дневной сетке из очереди,
# либо кнопкой в ту самую минуту. Из-за этого пропала Пальмира: анонсы
# были написаны и ждали подтверждения ровно те три дня, когда владелица
# стояла на турнире с камерой и в кабинет не заходила.
#
# Здесь наоборот: текст пишется заранее, а выходит сам.

async def ensure_timed_table():
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.timed_posts (
            id SERIAL PRIMARY KEY,
            text TEXT NOT NULL,
            photo TEXT,
            due_at TIMESTAMP NOT NULL,
            published_at TIMESTAMP,
            message_id BIGINT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")


async def timed_add(text: str, due_at, photo: str = None) -> int:
    await ensure_timed_table()
    pool = await get_pool()
    async with pool.acquire() as conn:
        return await conn.fetchval(
            f"INSERT INTO {SCHEMA}.timed_posts (text, photo, due_at) "
            "VALUES ($1, $2, $3) RETURNING id", text, photo, due_at)


async def timed_waiting(limit: int = 40) -> list:
    """Ещё не вышедшие, в порядке очереди"""
    await ensure_timed_table()
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"SELECT * FROM {SCHEMA}.timed_posts WHERE published_at IS NULL "
            "ORDER BY due_at LIMIT $1", limit)
    return [dict(r) for r in rows]


async def timed_due(now) -> list:
    """Чей час настал. Пропущенные тоже: сервис мог спать."""
    await ensure_timed_table()
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"SELECT * FROM {SCHEMA}.timed_posts WHERE published_at IS NULL "
            "AND due_at <= $1 ORDER BY due_at", now)
    return [dict(r) for r in rows]


async def timed_one(post_id: int):
    await ensure_timed_table()
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"SELECT * FROM {SCHEMA}.timed_posts WHERE id = $1", post_id)
    return dict(row) if row else None


async def timed_mark(post_id: int, message_id: int = None) -> bool:
    await ensure_timed_table()
    pool = await get_pool()
    async with pool.acquire() as conn:
        done = await conn.execute(
            f"UPDATE {SCHEMA}.timed_posts SET published_at = CURRENT_TIMESTAMP, "
            "message_id = $2 WHERE id = $1", post_id, message_id)
    return done.endswith("1")


async def timed_delete(post_id: int) -> bool:
    await ensure_timed_table()
    pool = await get_pool()
    async with pool.acquire() as conn:
        done = await conn.execute(
            f"DELETE FROM {SCHEMA}.timed_posts WHERE id = $1", post_id)
    return done.endswith("1")
