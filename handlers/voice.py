"""Голосовые в бизнес-переписке.

- Голосовое собеседника (и моё, пока режим выключен): ответ с расшифровкой.
- Моё голосовое при включённом режиме «мои голосовые → текст» (`/voice`, `.voice`):
  распознать, отправить текст от моего имени, удалить голосовое. Если отправить или удалить
  нельзя (окно 24 часа закрыто, нет прав) — голосовое остаётся, текст приходит в чат бота.
"""

import logging
from datetime import datetime, timezone

from telegram import Message, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from db import repo
from handlers.archive import get_pool, save_own_message, save_transcript
from handlers.common import chat_name, notify_owner, telegram_reason
from services import owner
from services.business import replace_voice_block_reason, voice_to_text_enabled
from services.text_cleaner import clean_text
from services.transcriber import transcribe

logger = logging.getLogger(__name__)

# Запас на заголовок "username надиктовал (1/9):\n\n" + HTML-теги
CHUNK_SIZE = 3900


def split_text(text: str) -> list[str]:
    """Разбивает текст на части по CHUNK_SIZE, стараясь не резать по середине предложения."""
    if len(text) <= CHUNK_SIZE:
        return [text]

    chunks = []
    while text:
        if len(text) <= CHUNK_SIZE:
            chunks.append(text)
            break

        # Ищем место разрыва: сначала абзац, затем предложение, затем пробел
        cut = text.rfind("\n\n", 0, CHUNK_SIZE)
        if cut == -1:
            cut = text.rfind("\n", 0, CHUNK_SIZE)
        if cut == -1:
            cut = text.rfind(". ", 0, CHUNK_SIZE)
            if cut != -1:
                cut += 1  # включаем точку в чанк
        if cut == -1:
            cut = text.rfind(" ", 0, CHUNK_SIZE)
        if cut == -1:
            cut = CHUNK_SIZE  # жёсткий разрыв

        chunks.append(text[:cut].strip())
        text = text[cut:].strip()

    return chunks


async def _own_voice_mode(msg: Message, context: ContextTypes.DEFAULT_TYPE):
    """Если это моё голосовое и режим «в текст» включён — (подключение, строка чата), иначе None."""
    if msg.from_user is None or msg.sender_business_bot is not None:
        return None
    try:
        pool = await get_pool(context)
        if pool is None or not await owner.is_owner(msg, context.bot, pool):
            return None
        connection = await owner.get_connection(context.bot, msg.business_connection_id, pool)
        if connection is None:
            return None
        chat = await repo.get_chat(pool, msg.chat.id)
        owner_settings = await repo.get_owner_settings(pool, connection["user_id"])
        if not voice_to_text_enabled(chat["settings"] if chat else None, owner_settings):
            return None
        return connection, chat
    except Exception:
        logger.exception("Не удалось проверить режим «мои голосовые → текст» в чате %s", msg.chat.id)
        return None


async def own_voice_to_text(msg: Message, context: ContextTypes.DEFAULT_TYPE, connection: dict,
                            chat) -> None:
    """Моё голосовое → текст от моего имени; голосовое удаляется. Не вышло — текст в чат бота."""
    where = f"Чат «{chat_name(msg.chat)}»"
    try:
        voice_file = await context.bot.get_file(msg.voice.file_id)
        raw_text = await transcribe(bytes(await voice_file.download_as_bytearray()))
    except Exception as e:
        logger.error("Не удалось распознать моё голосовое в чате %s: %s", msg.chat.id, e,
                     exc_info=True)
        await notify_owner(context, connection,
                           f"{where}: не удалось распознать моё голосовое, оно осталось как есть.")
        return
    if not raw_text.strip():
        await notify_owner(context, connection,
                           f"{where}: в моём голосовом не распознана речь, оно осталось как есть.")
        return

    text = await clean_text(raw_text)
    await save_transcript(context, msg.chat.id, msg.message_id, text)

    reason = replace_voice_block_reason(
        connection, chat["last_incoming_at"] if chat else None, datetime.now(timezone.utc))
    if reason is None:
        try:
            reply_to = msg.reply_to_message.message_id if msg.reply_to_message else None
            for i, chunk in enumerate(split_text(text)):
                sent = await context.bot.send_message(
                    chat_id=msg.chat.id,
                    text=chunk,
                    business_connection_id=msg.business_connection_id,
                    reply_to_message_id=reply_to if i == 0 else None,
                )
                await save_own_message(context, sent, connection["user_id"])
        except TelegramError as e:
            reason = telegram_reason(e)
    if reason is not None:
        await notify_owner(context, connection,
                           f"{where}: голосовое оставил как есть — {reason}.\n\nТекст:\n{text}")
        return

    try:
        await context.bot.delete_business_messages(
            business_connection_id=msg.business_connection_id, message_ids=[msg.message_id])
    except TelegramError as e:
        await notify_owner(
            context, connection,
            f"{where}: текст отправил, но голосовое удалить не смог — {telegram_reason(e)}.")


async def business_voice_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.business_message
    if not msg or not msg.voice:
        return

    if owner.allowed_owner_ids():
        # Белый список задан: чужое подключение не тратит распознавание и ключи.
        owner_id = await owner.get_owner_id(
            context.bot, msg.business_connection_id, await get_pool(context))
        if owner_id is None or not owner.is_allowed_owner(owner_id):
            logger.warning("Голосовое через чужое подключение %s — пропускаю",
                           msg.business_connection_id)
            return

    own =await _own_voice_mode(msg, context)
    if own is not None:
        await own_voice_to_text(msg, context, *own)
        return

    business_connection_id = msg.business_connection_id
    chat_id = msg.chat.id
    message_id = msg.message_id
    username = msg.from_user.username or msg.from_user.first_name

    logger.info("Voice from @%s in chat %s (business_connection_id=%s)",
                username, chat_id, business_connection_id)

    # 1. Одна заглушка (reply на голосовое) — дальше только редактируем её,
    #    в Telegram больше ничего не шлём (кроме доп. частей очень длинного текста).
    draft = await context.bot.send_message(
        chat_id=chat_id,
        text=f"{username} надиктовал:\n\n<i>🎙 Распознаю голосовое…</i>",
        parse_mode="HTML",
        reply_to_message_id=message_id,
        business_connection_id=business_connection_id,
    )

    async def _edit(text: str) -> None:
        await context.bot.edit_message_text(
            chat_id=chat_id,
            message_id=draft.message_id,
            text=text,
            parse_mode="HTML",
            business_connection_id=business_connection_id,
        )

    # 2. Скачать аудио и транскрибировать (повторные попытки внутри transcribe)
    try:
        voice_file = await context.bot.get_file(msg.voice.file_id)
        audio_bytes = await voice_file.download_as_bytearray()
        raw_text = await transcribe(bytes(audio_bytes))
    except Exception as e:
        logger.error("Transcription failed for @%s: %s", username, e, exc_info=True)
        await _edit(f"{username} надиктовал:\n\n<i>❌ Не удалось распознать (ошибка сервиса)</i>")
        return

    logger.info("Raw transcription: %s", raw_text[:100])

    # 3. Пусто даже после всех попыток — речь не распознана
    if not raw_text.strip():
        await _edit(f"{username} надиктовал:\n\n<i>🎙 Не удалось распознать речь</i>")
        return

    # 4. Постобработка (аккуратная правка через OpenRouter)
    clean = await clean_text(raw_text)
    logger.info("Clean transcription: %s", clean[:100])

    # Расшифровка — в архив, к строке этого голосового (если архив включён)
    await save_transcript(context, chat_id, message_id, clean)

    # 5. Финальный ответ: первый чанк редактирует заглушку, остальные — досылаем
    chunks = split_text(clean)
    total = len(chunks)
    pagination = total > 1

    for i, chunk in enumerate(chunks, start=1):
        header = f"{username} надиктовал ({i}/{total}):\n\n" if pagination else f"{username} надиктовал:\n\n"
        text = f"{header}<i>{chunk}</i>"

        if i == 1:
            await _edit(text)
        else:
            await context.bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode="HTML",
                business_connection_id=business_connection_id,
            )
