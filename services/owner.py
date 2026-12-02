"""«Это владелец?» — общий помощник для команд и архива.

Команды бот должен выполнять только для владельца бизнес-подключения: иначе собеседник
мог бы набрать команду в переписке и получить чужие данные.

Владельца подключения узнаём по цепочке: память процесса → таблица business_connections →
запрос get_business_connection к Telegram (ответ сохраняется в память и в таблицу).
"""

import logging
import os

from telegram import Bot, BusinessConnection, Message

from db import repo
from services.archive_rows import connection_row

logger = logging.getLogger(__name__)

# id подключения → строка подключения (как в таблице business_connections)
_connections: dict[str, dict] = {}


def clear_cache() -> None:
    _connections.clear()


def allowed_owner_ids() -> set[int]:
    """Необязательный белый список владельцев из OWNER_USER_IDS (id через запятую)."""
    raw = os.environ.get("OWNER_USER_IDS", "")
    return {int(part) for part in raw.replace(" ", "").split(",") if part.lstrip("-").isdigit()}


def is_allowed_owner(user_id: int) -> bool:
    """Белый список не задан — подходит любой владелец подключения."""
    allowed = allowed_owner_ids()
    return not allowed or user_id in allowed


def data_scope(user_id: int) -> int | None:
    """Какие чаты архива показывать владельцу в чате бота.

    Владелец из OWNER_USER_IDS видит весь архив (включая чаты, догруженные внешним импортом) — None.
    Если белый список не задан, каждый видит только чаты своих бизнес-подключений — его id.
    """
    return None if user_id in allowed_owner_ids() else user_id


async def remember_connection(connection: BusinessConnection, db=None) -> dict:
    """Запоминает подключение (обновление business_connection или ответ Telegram)."""
    row = connection_row(connection)
    _connections[row["id"]] = row
    if db is not None:
        try:
            await repo.upsert_business_connection(db, row)
        except Exception as e:
            logger.error("Не удалось сохранить бизнес-подключение %s: %s", row["id"], e)
    return row


async def get_connection(bot: Bot, connection_id: str, db=None) -> dict | None:
    """Строка подключения или None, если узнать не удалось (ошибка в логе)."""
    cached = _connections.get(connection_id)
    if cached is not None:
        return cached
    if db is not None:
        try:
            record = await repo.get_business_connection(db, connection_id)
        except Exception as e:
            logger.error("Не удалось прочитать бизнес-подключение %s из базы: %s", connection_id, e)
            record = None
        if record is not None:
            row = dict(record)
            _connections[connection_id] = row
            return row
    try:
        connection = await bot.get_business_connection(connection_id)
    except Exception as e:
        logger.error("Telegram не отдал бизнес-подключение %s: %s", connection_id, e)
        return None
    return await remember_connection(connection, db)


async def get_owner_id(bot: Bot, connection_id: str, db=None) -> int | None:
    """id владельца бизнес-подключения или None, если узнать не удалось."""
    row = await get_connection(bot, connection_id, db)
    return row["user_id"] if row else None


async def is_owner(message: Message, bot: Bot, db=None) -> bool:
    """Сообщение написал владелец?

    - бизнес-сообщение: отправитель — владелец этого подключения;
    - личный чат с ботом: пользователь — владелец какого-либо известного подключения;
    - всё остальное (группы, каналы, сообщения без отправителя) — нет.
    Если задан OWNER_USER_IDS, владельцем считается только пользователь из списка.
    Когда уверенности нет (Telegram и база недоступны) — ответ «нет».
    """
    user = message.from_user
    if user is None or not is_allowed_owner(user.id):
        return False

    if message.business_connection_id:
        owner_id = await get_owner_id(bot, message.business_connection_id, db)
        return owner_id is not None and owner_id == user.id

    if message.chat.type != "private":
        return False
    if any(row["user_id"] == user.id for row in _connections.values()):
        return True
    if db is not None:
        try:
            return await repo.is_connection_owner(db, user.id)
        except Exception as e:
            logger.error("Не удалось проверить владельца %s по базе: %s", user.id, e)
    return False
