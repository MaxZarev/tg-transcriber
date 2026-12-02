"""Архив переписки: бизнес-обновления складываются в Postgres.

Обработчики регистрируются в отдельной группе PTB (ARCHIVE_GROUP), которая срабатывает
раньше остальных. Любая ошибка архива только пишется в лог: голосовые и команды
продолжают работать, даже если базы нет.
"""

import logging

from telegram import Message, Update
from telegram.ext import (
    Application,
    BusinessConnectionHandler,
    BusinessMessagesDeletedHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from db import Database, repo
from services import owner
from services.archive_rows import chat_row, message_row, user_row

logger = logging.getLogger(__name__)

ARCHIVE_GROUP = -1
DB_KEY = "db"


async def get_pool(context: ContextTypes.DEFAULT_TYPE):
    """Пул базы или None, если архив выключен либо база сейчас недоступна."""
    database: Database | None = context.bot_data.get(DB_KEY)
    return await database.pool() if database is not None else None


def is_bot_chat(msg) -> bool:
    """Личный чат, где собеседник — бот. Имена ботов в Telegram всегда кончаются на «bot»."""
    if msg.chat.type != "private":
        return False
    sender = msg.from_user
    if sender is not None and sender.is_bot and sender.id == msg.chat.id:
        return True
    return (msg.chat.username or "").lower().endswith("bot")


async def archive_message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """business_message и edited_business_message: новое сообщение или правка."""
    msg = update.business_message or update.edited_business_message
    if msg is None or is_bot_chat(msg):
        return  # переписки с ботами в архив не берём
    try:
        pool = await get_pool(context)
        if pool is None:
            return
        owner_id = None
        if msg.business_connection_id:
            owner_id = await owner.get_owner_id(context.bot, msg.business_connection_id, pool)
        if owner.allowed_owner_ids() and owner_id not in owner.allowed_owner_ids():
            return  # задан белый список: чужие и неопознанные подключения не архивируем
        await repo.save_message(
            pool,
            message_row(msg, owner_id),
            chat=chat_row(msg.chat, msg.business_connection_id),
            sender=user_row(msg.from_user) if msg.from_user else None,
        )
    except Exception:
        logger.exception("Архив: не удалось сохранить сообщение %s в чате %s",
                         msg.message_id, msg.chat.id)


async def archive_deleted_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """deleted_business_messages: ставим отметку об удалении, текст остаётся."""
    deleted = update.deleted_business_messages
    if deleted is None:
        return
    try:
        pool = await get_pool(context)
        if pool is None:
            return
        await repo.mark_deleted(pool, deleted.chat.id, list(deleted.message_ids))
    except Exception:
        logger.exception("Архив: не удалось пометить удалённые сообщения в чате %s",
                         deleted.chat.id)


async def archive_connection_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """business_connection: бот подключён, отключён или изменились его права."""
    connection = update.business_connection
    if connection is None:
        return
    try:
        pool = await get_pool(context)
        row = await owner.remember_connection(connection, pool)
        logger.info("Бизнес-подключение %s: владелец %s, включено=%s, может отвечать=%s",
                    row["id"], row["user_id"], row["is_enabled"], row["can_reply"])
    except Exception:
        logger.exception("Архив: не удалось сохранить бизнес-подключение %s", connection.id)


async def save_transcript(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, transcript: str
) -> None:
    """Записывает расшифровку голосового в его строку архива. Ошибки — только в лог."""
    try:
        pool = await get_pool(context)
        if pool is None:
            return
        if not await repo.set_transcript(pool, chat_id, message_id, transcript):
            logger.warning("Архив: голосовое %s в чате %s не найдено, расшифровка не записана",
                           message_id, chat_id)
    except Exception:
        logger.exception("Архив: не удалось записать расшифровку %s в чате %s",
                         message_id, chat_id)


async def save_own_message(
    context: ContextTypes.DEFAULT_TYPE, msg, owner_id: int | None
) -> None:
    """Пишет в архив сообщение, которое бот отправил или исправил от имени владельца.

    Telegram пришлёт о нём и обычное обновление, но так архив верен сразу. Ошибки — в лог.
    """
    if not isinstance(msg, Message):
        return
    try:
        pool = await get_pool(context)
        if pool is None:
            return
        row = message_row(msg, owner_id)
        row["is_outgoing"] = True
        await repo.save_message(pool, row, chat=chat_row(msg.chat, msg.business_connection_id))
    except Exception:
        logger.exception("Архив: не удалось сохранить сообщение бота %s в чате %s",
                         msg.message_id, msg.chat.id)


def register_archive_handlers(app: Application) -> None:
    app.add_handler(
        MessageHandler(filters.UpdateType.BUSINESS_MESSAGES, archive_message_handler),
        group=ARCHIVE_GROUP,
    )
    app.add_handler(BusinessMessagesDeletedHandler(archive_deleted_handler), group=ARCHIVE_GROUP)
    app.add_handler(BusinessConnectionHandler(archive_connection_handler), group=ARCHIVE_GROUP)
