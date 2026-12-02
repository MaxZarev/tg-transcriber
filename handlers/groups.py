"""Группы: переписка группового чата складывается в тот же архив, что и личные переписки.

Бот пишет в архив только разрешённые группы:
- группа, в которую бота добавил владелец (id из OWNER_USER_IDS), — отметка
  `archive: true` в chats.settings;
- группа из списка ARCHIVE_GROUP_IDS (запасной путь, если бот был выключен в момент добавления).

Из группы, куда бота добавил кто-то другой, бот сразу выходит. Без OWNER_USER_IDS
владельцем не считается никто: бот выходит из любой группы, кроме перечисленных в списке.

Текст из групп — чужие данные. Здесь он только сохраняется: ни команд,
ни обращений к языковой модели по тексту группы в этом модуле нет и быть не должно.
Голосовые распознаются локально (GigaAM) и молча дописываются в архив.

Единственное, что бот пишет в группу, — расшифровка голосового самого владельца ответом
на это голосовое, и только если владелец включил это: `/gvoice on` в чате бота (для всех групп)
или `/gvoice on|off|auto` в самой группе (для неё одной). Чужое голосовое бот расшифровывает
только по команде владельца `/text` ответом на него (`/text me` — текст владельцу в личку).
Команды в группах исполняются только от владельца (OWNER_USER_IDS); от остальных — обычный текст.
Сам на чужие голосовые бот не отвечает никогда.
"""

import logging
import os

from telegram import ReplyParameters, Update
from telegram.ext import Application, ChatMemberHandler, ContextTypes, MessageHandler, filters

from db import repo
from handlers.archive import ARCHIVE_GROUP, get_pool, save_transcript
from services import owner
from services.archive_rows import chat_row, message_row, user_row
from services.transcriber import transcribe

GROUP_VOICE_REPLY_SETTING = "group_voice_reply"  # ключ в owner_settings.settings
MESSAGE_LIMIT = 4096

logger = logging.getLogger(__name__)

ARCHIVE_SETTING = "archive"       # ключ в chats.settings: писать ли группу в архив
ADDED_BY_SETTING = "added_by"     # кто добавил бота (id пользователя)
GROUP_TYPES = ("group", "supergroup")
MAX_VOICE_BYTES = 20 * 1024 * 1024  # больше Bot API скачать не даёт
_IN_CHAT = ("member", "administrator", "restricted", "creator")

# id группы → разрешена ли (память процесса; источник правды — chats.settings)
_approved: dict[int, bool] = {}


def clear_cache() -> None:
    _approved.clear()


def env_group_ids() -> set[int]:
    """Необязательный список групп из ARCHIVE_GROUP_IDS (id через запятую, вида -100…)."""
    raw = os.environ.get("ARCHIVE_GROUP_IDS", "")
    return {int(part) for part in raw.replace(" ", "").split(",") if part.lstrip("-").isdigit()}


def is_owner_id(user_id: int | None) -> bool:
    """Владелец — только пользователь из OWNER_USER_IDS. Список пуст — владельцев нет."""
    return user_id is not None and user_id in owner.allowed_owner_ids()


async def is_archived(chat_id: int, pool) -> bool:
    """Группа разрешена для архива? Когда уверенности нет — «нет»."""
    if chat_id in env_group_ids():
        return True
    cached = _approved.get(chat_id)
    if cached is not None:
        return cached
    if pool is None:
        return False
    chat = await repo.get_chat(pool, chat_id)
    approved = bool(chat and (chat["settings"] or {}).get(ARCHIVE_SETTING))
    _approved[chat_id] = approved
    return approved


async def _approve(chat, pool, added_by: int | None = None) -> None:
    _approved[chat.id] = True
    if pool is None:
        return
    await repo.upsert_chat(pool, chat_row(chat))
    await repo.set_chat_setting(pool, chat.id, ARCHIVE_SETTING, True)
    if added_by is not None:
        await repo.set_chat_setting(pool, chat.id, ADDED_BY_SETTING, added_by)


async def membership_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """my_chat_member: бота добавили в группу или убрали из неё."""
    change = update.my_chat_member
    if change is None or change.chat.type not in GROUP_TYPES:
        return
    chat = change.chat
    was_in = change.old_chat_member.status in _IN_CHAT
    now_in = change.new_chat_member.status in _IN_CHAT
    try:
        if now_in and not was_in:
            actor_id = change.from_user.id if change.from_user else None
            if is_owner_id(actor_id):
                await _approve(chat, await get_pool(context), added_by=actor_id)
                logger.info("Группа %s: бота добавил владелец, переписка идёт в архив", chat.id)
            elif chat.id in env_group_ids():
                await _approve(chat, await get_pool(context))
                logger.info("Группа %s: из списка ARCHIVE_GROUP_IDS, переписка идёт в архив", chat.id)
            else:
                _approved[chat.id] = False
                logger.warning("Группа %s: бота добавил не владелец (%s) — выхожу", chat.id, actor_id)
                await context.bot.leave_chat(chat.id)
        elif was_in and not now_in:
            _approved[chat.id] = False
            pool = await get_pool(context)
            if pool is not None:
                await repo.set_chat_setting(pool, chat.id, ARCHIVE_SETTING, False)
            logger.info("Группа %s: бота убрали, архив остановлен (собранное остаётся)", chat.id)
    except Exception:
        logger.exception("Группы: не удалось обработать изменение участия в чате %s", chat.id)


async def group_message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """message и edited_message в группе: новое сообщение или правка."""
    msg = update.message or update.edited_message
    if msg is None or msg.chat.type not in GROUP_TYPES:
        return
    try:
        pool = await get_pool(context)
        if pool is None or not await is_archived(msg.chat.id, pool):
            return
        row = message_row(msg, None)
        row["is_outgoing"] = is_owner_id(msg.from_user.id if msg.from_user else None)
        await repo.save_message(
            pool,
            row,
            chat=chat_row(msg.chat),
            sender=user_row(msg.from_user) if msg.from_user else None,
        )
        if update.message is not None and await owner_group_command(msg, context, pool):
            return
        if update.message is not None and (msg.voice or msg.video_note):
            # Распознавание не должно задерживать остальные сообщения — отдельной задачей
            context.application.create_task(transcribe_group_voice(msg, context), update=update)
        if msg.migrate_to_chat_id:
            # Группа стала супергруппой: у неё новый id, разрешение переезжает вместе с ней
            _approved[msg.migrate_to_chat_id] = True
            await repo.upsert_chat(pool, {**chat_row(msg.chat), "id": msg.migrate_to_chat_id,
                                          "type": "supergroup"})
            await repo.set_chat_setting(pool, msg.migrate_to_chat_id, ARCHIVE_SETTING, True)
    except Exception:
        logger.exception("Группы: не удалось сохранить сообщение %s в чате %s",
                         msg.message_id, msg.chat.id)


async def transcribe_group_voice(msg, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Голосовое или кружок в группе: расшифровка в архив; на моё голосовое — ещё и ответом, если включено."""
    media = msg.voice or msg.video_note
    try:
        if media.file_size and media.file_size > MAX_VOICE_BYTES:
            return
        voice_file = await context.bot.get_file(media.file_id)
        text = (await transcribe(bytes(await voice_file.download_as_bytearray()))).strip()
        if not text:
            return
        await save_transcript(context, msg.chat.id, msg.message_id, text)
    except Exception:
        logger.exception("Группы: не удалось распознать голосовое %s в чате %s",
                         msg.message_id, msg.chat.id)
        return
    try:
        if await _reply_wanted(msg, context):
            for start in range(0, len(text), MESSAGE_LIMIT):
                await context.bot.send_message(
                    msg.chat.id, text[start:start + MESSAGE_LIMIT],
                    reply_parameters=ReplyParameters(msg.message_id,
                                                     allow_sending_without_reply=True))
    except Exception:
        logger.exception("Группы: не удалось ответить расшифровкой на голосовое %s в чате %s",
                         msg.message_id, msg.chat.id)


GROUP_COMMANDS = ("gvoice", "text")
_GVOICE_VALUES = {"on": True, "off": False, "auto": "auto"}


def parse_group_command(text: str | None, bot_username: str | None) -> tuple[str, str] | None:
    """Команда в группе → (имя, аргумент); не наша команда → None.

    `/gvoice@другой_бот` — чужая команда, не наша.
    """
    parts = (text or "").split()
    if not parts or not parts[0].startswith("/"):
        return None
    name, _, target = parts[0][1:].partition("@")
    name = name.lower()
    if name not in GROUP_COMMANDS:
        return None
    if target and target.lower() != (bot_username or "").lower():
        return None
    return name, (parts[1].lower() if len(parts) > 1 else "")


async def owner_group_command(msg, context: ContextTypes.DEFAULT_TYPE, pool) -> bool:
    """Команды в группе — только от владельца: `/gvoice on|off|auto` и `/text [me]`.

    Сообщение с командой бот удаляет, если у него есть на это право.
    """
    user_id = msg.from_user.id if msg.from_user else None
    if not is_owner_id(user_id):
        return False
    command = parse_group_command(msg.text, getattr(context.bot, "username", None))
    if command is None:
        return False
    name, arg = command
    if name == "gvoice":
        if arg not in _GVOICE_VALUES:
            return False
        await _set_group_voice(msg, context, pool, user_id, _GVOICE_VALUES[arg])
    else:
        # Распознавание может идти долго — отдельной задачей, чтобы не держать остальные сообщения
        context.application.create_task(text_command(msg, context, pool, user_id, to_owner=arg == "me"))
    try:
        await context.bot.delete_message(msg.chat.id, msg.message_id)
    except Exception:
        pass  # бот не администратор — команда просто остаётся в группе
    return True


async def _set_group_voice(msg, context, pool, user_id: int, value) -> None:
    """Настройка для этой группы; подтверждение — владельцу в личный чат с ботом."""
    await repo.set_chat_setting(pool, msg.chat.id, GROUP_VOICE_REPLY_SETTING,
                                None if value == "auto" else value)
    state = {True: "включена", False: "выключена", "auto": "как в общей настройке /gvoice"}[value]
    await _tell_owner(context, user_id,
                      f"Группа «{msg.chat.title}»: расшифровка моих голосовых — {state}.")


async def _tell_owner(context, user_id: int, text: str) -> None:
    try:
        for start in range(0, len(text), MESSAGE_LIMIT):
            await context.bot.send_message(user_id, text[start:start + MESSAGE_LIMIT])
    except Exception:
        logger.exception("Группы: не удалось написать владельцу в личный чат")


async def text_command(msg, context, pool, user_id: int, *, to_owner: bool) -> None:
    """`/text` ответом на голосовое, кружок, аудио или видео: расшифровка под ним в группе.

    `/text me` — расшифровка только владельцу в личный чат с ботом.
    """
    target = msg.reply_to_message
    media = target and (target.voice or target.video_note or target.audio or target.video)
    title = msg.chat.title
    if target is None:
        # Ответ на сообщение, которого бот не видел (отправлено до того, как его добавили
        # в обычную группу), приходит боту без reply_to_message — как будто ответа нет
        await _tell_owner(context, user_id,
                          f"Группа «{title}»: /text не дошёл до бота как ответ на сообщение. "
                          "Отправьте /text ответом (свайп или «Ответить») на голосовое. "
                          "Если запись прислали до того, как бота добавили в группу, бот её не видит — "
                          "перешлите её в группу ещё раз и ответьте /text уже на пересланную.")
        return
    if not media:
        await _tell_owner(context, user_id,
                          f"Группа «{title}»: /text нужно отправить ответом на голосовое, кружок, аудио или видео.")
        return
    try:
        row = await repo.get_message(pool, msg.chat.id, target.message_id)
        text = ((row["transcript"] if row else None) or "").strip()
        if not text:
            if media.file_size and media.file_size > MAX_VOICE_BYTES:
                await _tell_owner(context, user_id,
                                  f"Группа «{title}»: файл больше 20 МБ, Telegram не даёт боту его скачать.")
                return
            media_file = await context.bot.get_file(media.file_id)
            text = (await transcribe(bytes(await media_file.download_as_bytearray()))).strip()
            if text:
                await save_transcript(context, msg.chat.id, target.message_id, text)
        if not text:
            await _tell_owner(context, user_id, f"Группа «{title}»: в записи не нашлось речи.")
            return
        if to_owner:
            await _tell_owner(context, user_id, f"Группа «{title}», расшифровка:\n\n{text}")
            return
        for start in range(0, len(text), MESSAGE_LIMIT):
            await context.bot.send_message(
                msg.chat.id, text[start:start + MESSAGE_LIMIT],
                reply_parameters=ReplyParameters(target.message_id,
                                                 allow_sending_without_reply=True))
    except Exception:
        logger.exception("Группы: /text не сработал для сообщения %s в чате %s",
                         target.message_id, msg.chat.id)
        await _tell_owner(context, user_id, f"Группа «{title}»: не удалось распознать запись.")


async def _reply_wanted(msg, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Отвечать расшифровкой? Только на голосовое владельца; настройка группы важнее общей."""
    user_id = msg.from_user.id if msg.from_user else None
    if not is_owner_id(user_id):
        return False
    pool = await get_pool(context)
    if pool is None:
        return False
    chat = await repo.get_chat(pool, msg.chat.id)
    chat_value = ((chat["settings"] if chat else None) or {}).get(GROUP_VOICE_REPLY_SETTING)
    if chat_value is not None:
        return bool(chat_value)
    settings = await repo.get_owner_settings(pool, user_id)
    return bool(settings.get(GROUP_VOICE_REPLY_SETTING, False))


def register_group_handlers(app: Application) -> None:
    app.add_handler(
        MessageHandler(
            filters.ChatType.GROUPS
            & (filters.UpdateType.MESSAGE | filters.UpdateType.EDITED_MESSAGE),
            group_message_handler,
        ),
        group=ARCHIVE_GROUP,
    )
    app.add_handler(
        ChatMemberHandler(membership_handler, ChatMemberHandler.MY_CHAT_MEMBER),
        group=ARCHIVE_GROUP,
    )
