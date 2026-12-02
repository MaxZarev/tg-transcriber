"""Команды владельца прямо в переписке: `.export`, `.fix`, `.t`, `.sum`, `.voice`, `.help`, метка `!!`.

Выполняются только для сообщений владельца бизнес-подключения (services.owner.is_owner).
Такая же строка от собеседника — обычное сообщение: бот его не трогает и ничего не отвечает.
Команду бот сразу удаляет из переписки, результат присылает владельцу в чат с ботом.
После команды обработка обновления останавливается (ApplicationHandlerStop), чтобы
на неё не сработали голосовые и автоответы.
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timezone

from telegram import Message, MessageEntity, Update
from telegram.error import TelegramError
from telegram.ext import Application, ApplicationHandlerStop, ContextTypes, MessageHandler, filters

from db import repo
from handlers.archive import get_pool, save_own_message
from handlers.common import (
    HELP_TEXT, MESSAGE_LIMIT, chat_name, notify_owner, owner_chat_id, send_export, telegram_reason,
)
from services import llm, owner
from services.business import (
    VOICE_SETTING, delete_block_reason, edit_block_reason, reply_block_reason,
)
from services.chat_commands import (
    ChatCommand, CommandError, parse_chat_command, parse_export_args, parse_sum_args,
    parse_switch, split_fix_marker,
)
from services.export import build_export, clean_rows, dialog_lines, trim_to_budget

logger = logging.getLogger(__name__)

COMMANDS_GROUP = 0
NO_ARCHIVE = "архив выключен или база сейчас недоступна"

# Сущности, которые Telegram расставляет сам; остальное — оформление, которое правка сотрёт.
_AUTO_ENTITIES = {
    MessageEntity.MENTION, MessageEntity.HASHTAG, MessageEntity.CASHTAG,
    MessageEntity.BOT_COMMAND, MessageEntity.URL, MessageEntity.EMAIL,
    MessageEntity.PHONE_NUMBER,
}


def has_formatting(entities) -> bool:
    return any(e.type not in _AUTO_ENTITIES for e in entities or ())


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


@dataclass
class Call:
    """Всё, что нужно команде: сообщение, подключение владельца, база (может не быть)."""

    context: ContextTypes.DEFAULT_TYPE
    msg: Message
    connection: dict
    pool: object | None
    now: datetime

    @property
    def owner_id(self) -> int:
        return self.connection["user_id"]

    @property
    def where(self) -> str:
        return f"Чат «{chat_name(self.msg.chat)}»"

    async def tell(self, text: str) -> None:
        await notify_owner(self.context, self.connection, f"{self.where}: {text}")

    async def last_incoming_at(self) -> datetime | None:
        if self.pool is None:
            return None
        chat = await repo.get_chat(self.pool, self.msg.chat.id)
        return chat["last_incoming_at"] if chat else None

    async def dialog_rows(self, period) -> list:
        """Сообщения этой переписки за период, без самой команды."""
        rows = await repo.export_messages(
            self.pool, self.msg.chat.id, since=period.since(self.now), limit=period.limit)
        return [r for r in rows if r["message_id"] != self.msg.message_id]

    async def delete_command(self) -> None:
        """Убирает сообщение с командой из переписки; не вышло — пишет владельцу почему."""
        reason = delete_block_reason(self.connection)
        if reason is None:
            try:
                await self.context.bot.delete_business_messages(
                    business_connection_id=self.msg.business_connection_id,
                    message_ids=[self.msg.message_id],
                )
                return
            except TelegramError as e:
                reason = telegram_reason(e)
        await self.tell(f"не смог удалить команду из переписки — {reason}.")

    async def edit(self, message_id: int, text: str, *, caption: bool = False,
                   entities=None) -> None:
        """Правит сообщение от имени владельца и сразу обновляет архив. TelegramError — наружу."""
        bot = self.context.bot
        common = dict(chat_id=self.msg.chat.id, message_id=message_id,
                      business_connection_id=self.msg.business_connection_id)
        if caption:
            edited = await bot.edit_message_caption(
                caption=text, caption_entities=entities, **common)
        else:
            edited = await bot.edit_message_text(text=text, entities=entities, **common)
        await save_own_message(self.context, edited, self.owner_id)


# --- Команды ------------------------------------------------------------------

async def cmd_help(call: Call, arg: str) -> None:
    await call.delete_command()
    await notify_owner(call.context, call.connection, HELP_TEXT)


async def cmd_export(call: Call, arg: str) -> None:
    await call.delete_command()
    period, fmt = parse_export_args(arg)
    if call.pool is None:
        raise CommandError(NO_ARCHIVE)
    rows = await call.dialog_rows(period)
    chat = await repo.get_chat(call.pool, call.msg.chat.id)
    file = build_export(rows, chat=chat, fmt=fmt, period_label=period.label,
                        period_title=period.title, now=call.now)
    if file.count == 0:
        await call.tell(f"в архиве нет сообщений ({period.title}).")
        return
    await send_export(call.context, owner_chat_id(call.connection), file,
                      f"{call.where}: выгрузка, {period.title}, сообщений: {file.count}")


async def cmd_sum(call: Call, arg: str) -> None:
    await call.delete_command()
    period = parse_sum_args(arg)
    if call.pool is None:
        raise CommandError(NO_ARCHIVE)
    rows = await call.dialog_rows(period)
    rows = [r for r in clean_rows(rows) if not r.get("deleted_at")]
    if not rows:
        await call.tell(f"в архиве нет сообщений ({period.title}) — выжимать нечего.")
        return
    chat = await repo.get_chat(call.pool, call.msg.chat.id)
    lines = dialog_lines(rows, chat)
    kept = trim_to_budget(lines, llm.SUM_MAX_CHARS)
    try:
        summary = await llm.summarize("\n".join(kept), chat_name(call.msg.chat))
    except llm.LLMError as e:
        await call.tell(f"выжимка не получилась — {e}.")
        return
    note = f", вошли последние {len(kept)}" if len(kept) < len(lines) else ""
    await call.tell(f"выжимка, {period.title} (сообщений: {len(lines)}{note})\n\n{summary}")


async def cmd_voice(call: Call, arg: str) -> None:
    await call.delete_command()
    value = parse_switch(arg, allow_auto=True)
    if call.pool is None:
        raise CommandError(NO_ARCHIVE)
    if value == "status":
        chat = await repo.get_chat(call.pool, call.msg.chat.id)
        current = (chat["settings"] if chat else {}).get(VOICE_SETTING)
        state = {True: "включено", False: "выключено", None: "как в общей настройке (/voice)"}[current]
        await call.tell(f"мои голосовые → текст: {state}. Поменять: .voice on|off|auto")
        return
    if not await repo.set_chat_setting(call.pool, call.msg.chat.id, VOICE_SETTING, value):
        raise CommandError("чата ещё нет в архиве")
    state = {True: "включено", False: "выключено", None: "как в общей настройке (/voice)"}[value]
    await call.tell(f"мои голосовые → текст: {state}.")


async def cmd_template(call: Call, arg: str) -> None:
    """`.t <имя>`: сообщение с командой превращается в текст шаблона."""
    name = arg.split()[0] if arg.split() else ""
    try:
        if call.pool is None:
            raise CommandError(NO_ARCHIVE)
        template = await repo.get_template(call.pool, name, call.owner_id) if name else None
        if template is None:
            names = ", ".join(t["name"] for t in await repo.list_templates(call.pool, call.owner_id))
            known = f"Есть: {names}." if names else "Шаблонов пока нет — добавь: /templates add <имя> <текст>."
            raise CommandError((f"нет шаблона «{name}». " if name else "нужно имя: .t <имя>. ") + known)
        reason = reply_block_reason(call.connection, await call.last_incoming_at(), call.now)
        if reason:
            raise CommandError(f"шаблон «{template['name']}» не вставлен — {reason}.")
        text = template["text"].replace("{name}", call.msg.chat.first_name or "")[:MESSAGE_LIMIT]
        try:
            await call.edit(call.msg.message_id, text)
        except TelegramError as e:
            raise CommandError(
                f"шаблон «{template['name']}» не вставлен — {telegram_reason(e)}.") from e
    except CommandError:
        await call.delete_command()  # не оставляем «.t имя» перед собеседником
        raise


async def cmd_fix(call: Call, arg: str) -> None:
    """`.fix` ответом на моё сообщение: исправить его текст."""
    await call.delete_command()
    target = call.msg.reply_to_message
    if target is None:
        raise CommandError(".fix нужно отправить ответом на своё сообщение.")
    if target.from_user is None or target.from_user.id != call.owner_id:
        raise CommandError("править можно только свои сообщения.")
    is_caption = target.text is None
    text = target.caption if is_caption else target.text
    if not text:
        raise CommandError("в сообщении нет текста — править нечего.")
    if has_formatting(target.caption_entities if is_caption else target.entities):
        raise CommandError("в сообщении есть оформление (жирный, ссылки) — правка его сотрёт, не трогаю.")
    reason = edit_block_reason(
        call.connection, await call.last_incoming_at(), target.date, call.now,
        sent_by_bot=target.sender_business_bot is not None)
    if reason:
        raise CommandError(f"сообщение не исправлено — {reason}.")
    try:
        fixed = await llm.fix_text(text)
    except llm.LLMError as e:
        raise CommandError(f"сообщение не исправлено — {e}.") from e
    if fixed == text:
        await call.tell("ошибок в сообщении не нашёл.")
        return
    try:
        await call.edit(target.message_id, fixed[:MESSAGE_LIMIT], caption=is_caption)
    except TelegramError as e:
        raise CommandError(f"сообщение не исправлено — {telegram_reason(e)}.") from e


async def fix_marked(call: Call, body: str) -> None:
    """Метка `!!` в конце моего сообщения: исправить это сообщение и убрать метку."""
    msg = call.msg
    reason = edit_block_reason(call.connection, await call.last_incoming_at(), msg.date, call.now)
    if reason:
        raise CommandError(f"метка !! осталась, сообщение не исправлено — {reason}.")
    entities = None
    note = None
    fixed = body
    if has_formatting(msg.entities):
        # Оформление сохраняем: текст не правим, только убираем метку с конца.
        limit = _utf16_len(body)
        entities = [e for e in msg.entities if e.offset + e.length <= limit]
        note = "в сообщении есть оформление — текст не правил, только убрал метку !!."
    else:
        try:
            fixed = await llm.fix_text(body)
        except llm.LLMError as e:
            note = f"текст не исправлен ({e}), только убрал метку !!."
    try:
        await call.edit(msg.message_id, fixed[:MESSAGE_LIMIT], entities=entities)
    except TelegramError as e:
        raise CommandError(
            f"метка !! осталась, сообщение не исправлено — {telegram_reason(e)}.") from e
    if note:
        await call.tell(note)


_COMMANDS = {
    "help": cmd_help, "export": cmd_export, "sum": cmd_sum, "voice": cmd_voice,
    "t": cmd_template, "fix": cmd_fix,
}


async def business_text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.business_message
    if (msg is None or not msg.text or msg.from_user is None or msg.from_user.is_bot
            or msg.sender_business_bot is not None):
        return
    command: ChatCommand | None = parse_chat_command(msg.text)
    marked = None if command else split_fix_marker(msg.text)
    if command is None and marked is None:
        return

    pool = await get_pool(context)
    if not await owner.is_owner(msg, context.bot, pool):
        return  # собеседник набрал «.export» — это просто его сообщение
    connection = await owner.get_connection(context.bot, msg.business_connection_id, pool)
    if connection is None:
        return

    call = Call(context, msg, connection, pool, datetime.now(timezone.utc))
    label = f".{command.name}" if command else "метка !!"
    try:
        if command:
            await _COMMANDS[command.name](call, command.arg)
        else:
            await fix_marked(call, marked)
    except CommandError as e:
        await call.tell(str(e))
    except Exception:
        logger.exception("Команда %s в чате %s упала", label, msg.chat.id)
        await call.tell(f"{label} не выполнена: внутренняя ошибка, подробности в логе бота.")
    raise ApplicationHandlerStop


def register_chat_command_handlers(app: Application) -> None:
    app.add_handler(
        MessageHandler(filters.UpdateType.BUSINESS_MESSAGE & filters.TEXT, business_text_handler),
        group=COMMANDS_GROUP,
    )
