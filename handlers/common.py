"""Общее для обработчиков команд: сообщения владельцу в чат бота, имя чата, справка."""

import logging
from typing import Mapping

from telegram import Chat, InputFile
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from services.export import ExportFile

logger = logging.getLogger(__name__)

MESSAGE_LIMIT = 4096
MAX_FILE_BYTES = 45 * 1024 * 1024  # боты отправляют файлы до 50 МБ

HELP_TEXT = """\
Команды в переписке (пишу я, бот сразу удаляет команду; ответ приходит сюда):
.export [7d|30d|100|all] [md|json|txt] — выгрузить эту переписку файлом (по умолчанию 30d md)
.fix — ответом на моё сообщение: исправить орфографию и пунктуацию
текст !! — метка в конце сообщения: исправить его и убрать метку
.t <имя> — заменить это сообщение текстом шаблона ({name} — имя собеседника)
.sum [7d] — короткая выжимка переписки
.voice on|off|auto — заменять мои голосовые текстом в этой переписке (auto — как в /voice)
.help — эта справка

В этом чате:
/chats — последние активные переписки
/find <текст> — поиск по всем перепискам
/export <чат> [период] [формат] — выгрузка; чат — id, @username или часть имени
/templates — шаблоны; /templates add <имя> <текст>; /templates del <имя>
/voice on|off — заменять мои голосовые текстом во всех переписках
/gvoice on|off — в группах отвечать текстом под моими голосовыми (текст видят все)
  то же в самой группе: /gvoice on|off|auto — только для неё (auto — как в общей)
/text — в группе ответом на чужое голосовое, кружок, аудио или видео: текст под ним
  /text me — текст только мне, в этот чат
/rules — автоответы; /rules add <имя> [опции] | <слова через запятую> | <ответ>; \
/rules on|off|del <id>; подробно — /rules help
/help — эта справка

Периоды: 7d — дни, 24h — часы, 100 — последние сообщения, all — всё.
Править и отправлять бот может только там, где собеседник писал за последние 24 часа; \
мои сообщения правятся не позже 48 часов после отправки. Если заменить голосовое нельзя, \
оно остаётся, а текст приходит сюда."""


def split_message(text: str, limit: int = MESSAGE_LIMIT) -> list[str]:
    """Режет длинный текст на части по границам строк."""
    parts: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut <= 0:
            cut = limit
        parts.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        parts.append(text)
    return parts


async def send_text(context: ContextTypes.DEFAULT_TYPE, chat_id: int, text: str) -> bool:
    """Обычный текст в чат с ботом. Ошибка Telegram — в лог, False."""
    try:
        for part in split_message(text):
            await context.bot.send_message(chat_id=chat_id, text=part)
        return True
    except TelegramError as e:
        logger.error("Не удалось написать в чат %s: %s", chat_id, e)
        return False


def owner_chat_id(connection: Mapping) -> int:
    """Личный чат владельца с ботом (для личных чатов совпадает с id пользователя)."""
    return connection.get("user_chat_id") or connection["user_id"]


async def notify_owner(context: ContextTypes.DEFAULT_TYPE, connection: Mapping, text: str) -> bool:
    """Сообщение владельцу подключения в его чат с ботом."""
    return await send_text(context, owner_chat_id(connection), text)


async def send_export(context: ContextTypes.DEFAULT_TYPE, chat_id: int, file: ExportFile,
                      caption: str) -> bool:
    """Файл выгрузки в чат с ботом."""
    if len(file.content) > MAX_FILE_BYTES:
        return await send_text(context, chat_id,
                               f"{caption}\nФайл получился больше 45 МБ — сузь период.")
    try:
        await context.bot.send_document(
            chat_id=chat_id,
            document=InputFile(file.content, filename=file.filename),
            caption=caption[:1024],
        )
        return True
    except TelegramError as e:
        logger.error("Не удалось отправить выгрузку в чат %s: %s", chat_id, e)
        return await send_text(context, chat_id, f"Не удалось отправить файл выгрузки: {e}")


def chat_name(chat: Chat) -> str:
    """Имя собеседника для сообщений владельцу."""
    name = " ".join(p for p in (chat.first_name, chat.last_name) if p)
    return name or chat.title or (f"@{chat.username}" if chat.username else f"чат {chat.id}")


def telegram_reason(error: TelegramError) -> str:
    return f"Telegram отказал: {error.message}"
