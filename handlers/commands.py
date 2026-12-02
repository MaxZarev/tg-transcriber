"""Команды в личном чате с ботом: `/chats`, `/find`, `/export`, `/templates`, `/help`, `/start`.

Отвечаем только владельцу бизнес-подключения (services.owner.is_owner). Остальным бот
не отвечает вовсе — кроме короткой подсказки на `/start` тому, кому разрешено подключать бота.
"""

import functools
import logging
from datetime import datetime, timezone

from telegram import Message, Update
from telegram.ext import Application, CommandHandler, ContextTypes, filters

from db import repo
from handlers.archive import get_pool
from handlers.common import HELP_TEXT, send_export, send_text
from handlers.groups import GROUP_VOICE_REPLY_SETTING
from services import owner
from services.autoreply import RULES_HELP, describe_rule, parse_rule_spec
from services.business import VOICE_SETTING, voice_to_text_enabled
from services.chat_commands import (
    DEFAULT_EXPORT_PERIOD, FORMATS, CommandError, Period, parse_period, parse_switch,
)
from services.export import build_export, chat_title, msk

logger = logging.getLogger(__name__)

NO_ARCHIVE = "Архив выключен или база сейчас недоступна — эта команда не работает."
CHATS_LIMIT = 20
FIND_LIMIT = 10
TEMPLATE_NAME_MAX = 32

# Только новые сообщения в личном чате: правки сообщений и группы команды не запускают.
PRIVATE_COMMAND = filters.UpdateType.MESSAGE & filters.ChatType.PRIVATE


def command_arg(msg: Message) -> str:
    """Всё после самой команды, с переносами строк как набрано."""
    parts = (msg.text or "").split(None, 1)
    return parts[1].strip() if len(parts) > 1 else ""


def _from_person(msg: Message | None) -> bool:
    return (msg is not None and msg.from_user is not None and not msg.from_user.is_bot
            and msg.chat.type == "private")


def owner_command(need_db: bool = True):
    """Обёртка команды чата бота: только владелец, понятный ответ на ошибку."""

    def decorator(fn):
        @functools.wraps(fn)
        async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            msg = update.message
            if not _from_person(msg):
                return
            pool = await get_pool(context)
            if not await owner.is_owner(msg, context.bot, pool):
                return
            if need_db and pool is None:
                await send_text(context, msg.chat.id, NO_ARCHIVE)
                return
            try:
                await fn(msg, context, pool)
            except CommandError as e:
                await send_text(context, msg.chat.id, str(e))
            except Exception:
                logger.exception("Команда %r в чате бота упала", (msg.text or "")[:40])
                await send_text(context, msg.chat.id,
                                "Не получилось: внутренняя ошибка, подробности в логе бота.")

        return wrapper

    return decorator


async def start_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not _from_person(msg):
        return
    if await owner.is_owner(msg, context.bot, await get_pool(context)):
        await send_text(context, msg.chat.id, HELP_TEXT)
    elif owner.is_allowed_owner(msg.from_user.id):
        await send_text(
            context, msg.chat.id,
            "Это личный бизнес-бот. Подключи меня в Telegram: Настройки → Telegram для бизнеса → "
            "Чат-боты, выдай права «Отвечать на сообщения» и «Удалять сообщения» — и набери /help.",
        )


@owner_command(need_db=False)
async def help_handler(msg: Message, context, pool) -> None:
    await send_text(context, msg.chat.id, HELP_TEXT)


def _chat_line(chat) -> str:
    username = f" (@{chat['username']})" if chat["username"] else ""
    last = msk(chat["last_message_at"]).strftime("%d.%m %H:%M") if chat["last_message_at"] else "—"
    return f"{chat_title(chat)}{username} — id {chat['id']}, сообщений: {chat['message_count']}, последнее {last}"


@owner_command()
async def chats_handler(msg: Message, context, pool) -> None:
    chats = await repo.list_chats(pool, limit=CHATS_LIMIT,
                                  owner_id=owner.data_scope(msg.from_user.id))
    chats = [c for c in chats if c["message_count"]]
    if not chats:
        await send_text(context, msg.chat.id, "В архиве пока нет переписок.")
        return
    await send_text(context, msg.chat.id,
                    "Последние переписки (время московское):\n" + "\n".join(map(_chat_line, chats)))


@owner_command()
async def find_handler(msg: Message, context, pool) -> None:
    query = command_arg(msg)
    if not query:
        raise CommandError("Что искать? Формат: /find <текст>. Можно \"фразу в кавычках\" и -исключение.")
    hits = await repo.search_messages(pool, query, limit=FIND_LIMIT,
                                      owner_id=owner.data_scope(msg.from_user.id))
    if not hits:
        await send_text(context, msg.chat.id, f"По запросу «{query}» ничего не нашлось.")
        return
    lines = [f"Найдено (показаны последние {len(hits)}, время московское):"]
    for hit in hits:
        chat = {"id": hit["chat_id"], "first_name": hit["chat_first_name"],
                "last_name": hit["chat_last_name"], "title": hit["chat_title"],
                "username": hit["chat_username"]}
        who = "я" if hit["is_outgoing"] else "собеседник"
        mark = " (удалено)" if hit["deleted_at"] else ""
        lines.append(f"\n{chat_title(chat)} · {msk(hit['date']):%d.%m.%Y %H:%M} · {who}{mark}\n"
                     f"{hit['headline']}")
    await send_text(context, msg.chat.id, "\n".join(lines))


def parse_bot_export_args(arg: str) -> tuple[str, Period, str]:
    """`<чат> [период] [формат]`: период и формат снимаются с конца, остальное — чат."""
    tokens = arg.split()
    period: Period | None = None
    fmt: str | None = None
    while len(tokens) > 1:
        last = tokens[-1].lower()
        if fmt is None and last in FORMATS:
            fmt = last
        elif period is None and parse_period(last) is not None:
            period = parse_period(last)
        else:
            break
        tokens.pop()
    if not tokens:
        raise CommandError("Формат: /export <чат> [7d|30d|100|all] [md|json|txt]. "
                           "Чат — id, @username или часть имени (список: /chats).")
    return " ".join(tokens), period or DEFAULT_EXPORT_PERIOD, fmt or "md"


async def resolve_chat(pool, query: str, scope: int | None):
    """Чат по id, @username или части имени. Не найден или найдено несколько — CommandError."""
    if query.lstrip("-").isdigit():
        chat = await repo.get_chat_with_activity(pool, int(query), owner_id=scope)
        if chat is None:
            raise CommandError(f"Чата с id {query} в архиве нет. Список: /chats")
        return chat
    found = await repo.find_chats(pool, query, limit=8, owner_id=scope)
    if query.startswith("@"):
        exact = [c for c in found if (c["username"] or "").lower() == query[1:].lower()]
        found = exact or found
    if not found:
        raise CommandError(f"Чат «{query}» в архиве не нашёлся. Список: /chats")
    if len(found) > 1:
        raise CommandError("Подходит несколько чатов — уточни имя или возьми id:\n"
                           + "\n".join(map(_chat_line, found)))
    return found[0]


@owner_command()
async def export_handler(msg: Message, context, pool) -> None:
    query, period, fmt = parse_bot_export_args(command_arg(msg))
    chat = await resolve_chat(pool, query, owner.data_scope(msg.from_user.id))
    now = datetime.now(timezone.utc)
    rows = await repo.export_messages(pool, chat["id"], since=period.since(now), limit=period.limit)
    file = build_export(rows, chat=chat, fmt=fmt, period_label=period.label,
                        period_title=period.title, now=now)
    if file.count == 0:
        await send_text(context, msg.chat.id,
                        f"Чат «{chat_title(chat)}»: в архиве нет сообщений ({period.title}).")
        return
    await send_export(context, msg.chat.id, file,
                      f"Чат «{chat_title(chat)}»: выгрузка, {period.title}, сообщений: {file.count}")


@owner_command()
async def templates_handler(msg: Message, context, pool) -> None:
    arg = command_arg(msg)
    user_id = msg.from_user.id
    action = arg.split(None, 1)[0].lower() if arg else ""
    rest = arg.split(None, 1)[1] if len(arg.split(None, 1)) > 1 else ""

    if action == "add":
        parts = rest.split(None, 1)
        if len(parts) < 2 or not parts[1].strip():
            raise CommandError("Формат: /templates add <имя> <текст>. Имя — одно слово.")
        name, text = parts[0], parts[1].strip()
        if len(name) > TEMPLATE_NAME_MAX:
            raise CommandError(f"Имя шаблона длиннее {TEMPLATE_NAME_MAX} символов.")
        if len(text) > 4096:
            raise CommandError("Текст шаблона длиннее 4096 символов — в одно сообщение не влезет.")
        created = await repo.save_template(pool, name, text, user_id)
        await send_text(context, msg.chat.id,
                        f"Шаблон «{name}» {'добавлен' if created else 'обновлён'}. В переписке: .t {name}")
        return
    if action == "del":
        name = rest.strip()
        if not name:
            raise CommandError("Формат: /templates del <имя>")
        deleted = await repo.delete_template(pool, name, user_id)
        await send_text(context, msg.chat.id,
                        f"Шаблон «{name}» удалён." if deleted else f"Шаблона «{name}» нет.")
        return
    if action:
        raise CommandError("Формат: /templates — список; /templates add <имя> <текст>; "
                           "/templates del <имя>")

    templates = await repo.list_templates(pool, user_id)
    if not templates:
        await send_text(context, msg.chat.id,
                        "Шаблонов пока нет. Добавить: /templates add <имя> <текст>")
        return
    lines = ["Шаблоны (в переписке: .t <имя>):"]
    for t in templates:
        preview = t["text"] if len(t["text"]) <= 200 else t["text"][:200] + "…"
        lines.append(f"\n{t['name']}\n{preview}")
    await send_text(context, msg.chat.id, "\n".join(lines))


@owner_command()
async def voice_handler(msg: Message, context, pool) -> None:
    """`/voice on|off` — заменять мои голосовые текстом во всех чатах (чат может решить иначе)."""
    value = parse_switch(command_arg(msg))
    if value == "status":
        settings = await repo.get_owner_settings(pool, msg.from_user.id)
        state = "включено" if voice_to_text_enabled(None, settings) else "выключено"
        await send_text(context, msg.chat.id,
                        f"Мои голосовые → текст: {state}. Поменять: /voice on|off. "
                        "Для одной переписки — .voice on|off|auto прямо в ней.")
        return
    await repo.set_owner_setting(pool, msg.from_user.id, VOICE_SETTING, value)
    await send_text(context, msg.chat.id,
                    "Мои голосовые → текст: " + ("включено." if value else "выключено.")
                    + " Чаты со своей настройкой (.voice on|off) остаются при ней.")


@owner_command()
async def gvoice_handler(msg: Message, context, pool) -> None:
    """`/gvoice on|off` — в группах отвечать расшифровкой на мои голосовые."""
    value = parse_switch(command_arg(msg))
    if value == "status":
        settings = await repo.get_owner_settings(pool, msg.from_user.id)
        state = "включено" if settings.get(GROUP_VOICE_REPLY_SETTING) else "выключено"
        await send_text(context, msg.chat.id,
                        f"Расшифровка моих голосовых в группах: {state}. Поменять: /gvoice on|off.")
        return
    await repo.set_owner_setting(pool, msg.from_user.id, GROUP_VOICE_REPLY_SETTING, bool(value))
    await send_text(context, msg.chat.id,
                    "Расшифровка моих голосовых в группах: "
                    + ("включена — бот отвечает текстом под моим голосовым, его видят все участники."
                       if value else "выключена — текст пишется только в архив."))


def _rule_id(token: str) -> int:
    token = token.strip().lstrip("#")
    if not token.isdigit():
        raise CommandError("Нужен номер правила из /rules, например: /rules off 3")
    return int(token)


@owner_command()
async def rules_handler(msg: Message, context, pool) -> None:
    """`/rules` — автоответы: список, add, on, off, del."""
    arg = command_arg(msg)
    user_id = msg.from_user.id
    action = arg.split(None, 1)[0].lower() if arg else ""
    rest = arg.split(None, 1)[1] if len(arg.split(None, 1)) > 1 else ""

    if action == "add":
        spec = parse_rule_spec(rest)
        chat_id = None
        where = "все чаты"
        if spec.chat_query:
            chat = await resolve_chat(pool, spec.chat_query, owner.data_scope(user_id))
            chat_id, where = chat["id"], chat_title(chat)
        rule_id = await repo.add_rule(pool, {
            "name": spec.name, "owner_id": user_id, "chat_id": chat_id,
            "match_type": spec.match_type, "pattern": spec.pattern, "reply_text": spec.reply_text,
            "active_from": spec.active_from, "active_to": spec.active_to,
            "weekdays": spec.weekdays, "cooldown_seconds": spec.cooldown_seconds,
            "priority": spec.priority,
        })
        await send_text(context, msg.chat.id,
                        f"Правило #{rule_id} «{spec.name}» добавлено и включено ({where}). "
                        f"Выключить: /rules off {rule_id}")
        return
    if action in ("on", "off", "del"):
        rule_id = _rule_id(rest)
        if action == "del":
            done = await repo.delete_rule(pool, rule_id, user_id)
            result = "удалено"
        else:
            done = await repo.set_rule_enabled(pool, rule_id, user_id, action == "on")
            result = "включено" if action == "on" else "выключено"
        await send_text(context, msg.chat.id,
                        f"Правило #{rule_id} {result}." if done else f"Правила #{rule_id} нет.")
        return
    if action in ("help", "?"):
        await send_text(context, msg.chat.id, RULES_HELP)
        return
    if action:
        raise CommandError("Не понял. /rules — список; /rules add …; /rules on|off|del <id>; "
                           "/rules help — как писать правила.")

    rules = await repo.list_rules(pool, user_id)
    if not rules:
        await send_text(context, msg.chat.id, "Правил автоответа пока нет.\n\n" + RULES_HELP)
        return
    lines = ["Автоответы (сверху — срабатывают раньше; время московское):"]
    for rule in rules:
        chat = {"id": rule["chat_id"], "first_name": rule["chat_first_name"],
                "last_name": rule["chat_last_name"], "title": rule["chat_title"],
                "username": rule["chat_username"]}
        lines.append("\n" + describe_rule(rule, chat_title(chat) if rule["chat_id"] else None))
    lines.append("\nКак писать правила: /rules help")
    await send_text(context, msg.chat.id, "\n".join(lines))


def register_bot_chat_handlers(app: Application, group: int = 0) -> None:
    for name, handler in (
        ("start", start_handler), ("help", help_handler), ("chats", chats_handler),
        ("find", find_handler), ("export", export_handler), ("templates", templates_handler),
        ("voice", voice_handler), ("gvoice", gvoice_handler), ("rules", rules_handler),
    ):
        app.add_handler(CommandHandler(name, handler, filters=PRIVATE_COMMAND), group=group)
