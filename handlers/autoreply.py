"""Автоответы по правилам из таблицы auto_rules.

Срабатывают только на свежие входящие сообщения людей в личной переписке: не на мои,
не на сообщения ботов, не на отправленное самим ботом. На одно сообщение — одно правило
(первое подходящее по приоритету); если оно на паузе в этом чате, бот молчит.
Обработчик стоит в группе после команд: команда владельца до него не доходит.
"""

import logging
from datetime import datetime, timedelta, timezone

from telegram import Update
from telegram.error import TelegramError
from telegram.ext import Application, ContextTypes, MessageHandler, filters

from db import repo
from handlers.archive import get_pool, save_own_message
from handlers.common import chat_name, notify_owner, telegram_reason
from services import owner
from services.autoreply import pick_rule, render_reply
from services.business import reply_block_reason

logger = logging.getLogger(__name__)

AUTOREPLY_GROUP = 1
# Бот мог лежать и получить старые сообщения пачкой — на несвежее не отвечаем.
MAX_MESSAGE_AGE = timedelta(minutes=10)


async def autoreply_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.business_message
    if msg is None or msg.chat.type != "private" or not msg.business_connection_id:
        return
    sender = msg.from_user
    if sender is None or sender.is_bot or msg.sender_business_bot is not None \
            or msg.via_bot is not None:
        return
    text = msg.text or msg.caption
    now = datetime.now(timezone.utc)
    if not text or now - msg.date > MAX_MESSAGE_AGE:
        return

    try:
        pool = await get_pool(context)
        if pool is None:
            return
        connection = await owner.get_connection(context.bot, msg.business_connection_id, pool)
        if connection is None:
            return  # не знаем владельца — не можем отличить мои сообщения от входящих
        owner_id = connection["user_id"]
        if sender.id == owner_id or not owner.is_allowed_owner(owner_id):
            return
        if reply_block_reason(connection, None, now):
            return  # нет права отвечать или подключение выключено

        rules = await repo.rules_for_chat(pool, msg.chat.id, owner_id)
        rule = pick_rule(rules, msg.chat.id, text, now)
        if rule is None:
            return
        reply = render_reply(rule, sender.first_name)
        if not reply:
            return
        if not await repo.claim_rule_fire(pool, rule["id"], msg.chat.id, now,
                                          rule["cooldown_seconds"]):
            return
    except Exception:
        logger.exception("Автоответ: ошибка при выборе правила в чате %s", msg.chat.id)
        return

    try:
        sent = await context.bot.send_message(
            chat_id=msg.chat.id, text=reply, business_connection_id=msg.business_connection_id)
    except TelegramError as e:
        logger.error("Автоответ «%s» в чате %s не отправлен: %s", rule["name"], msg.chat.id, e)
        await notify_owner(context, connection,
                           f"Чат «{chat_name(msg.chat)}»: автоответ «{rule['name']}» не отправлен — "
                           f"{telegram_reason(e)}.")
        return
    logger.info("Автоответ «%s» (#%s) в чате %s", rule["name"], rule["id"], msg.chat.id)
    await save_own_message(context, sent, owner_id)


def register_autoreply_handlers(app: Application) -> None:
    app.add_handler(
        MessageHandler(
            filters.UpdateType.BUSINESS_MESSAGE & (filters.TEXT | filters.CAPTION),
            autoreply_handler,
        ),
        group=AUTOREPLY_GROUP,
    )
