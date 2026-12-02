"""Что бизнес-боту разрешено в чате: права подключения и окна Telegram (24 ч и 48 ч).

По Bot API (проверено 11.11.2026, Bot API 10.4):
- `can_reply` — отправлять и править можно только в личных чатах, где за последние 24 часа
  было входящее сообщение;
- сообщения, отправленные не ботом, правятся только в течение 48 часов после отправки;
- удалять чужие для бота сообщения (мои команды, мои голосовые) можно с правом
  `can_delete_all_messages`; свои — с `can_delete_sent_messages`.

Функции возвращают причину отказа понятной фразой или None, если препятствий не видно.
Время последнего входящего берётся из архива (chats.last_incoming_at); если оно неизвестно,
не отказываем заранее — пробуем, и ошибку Telegram обрабатывает вызывающий код.
"""

from datetime import datetime, timedelta
from typing import Mapping

REPLY_WINDOW = timedelta(hours=24)
EDIT_WINDOW = timedelta(hours=48)


def has_right(connection: Mapping | None, name: str) -> bool:
    if not connection:
        return False
    if name == "can_reply" and connection.get("can_reply"):
        return True
    return bool((connection.get("rights") or {}).get(name))


def reply_block_reason(connection: Mapping | None, last_incoming_at: datetime | None,
                       now: datetime) -> str | None:
    """Почему нельзя отправить или исправить сообщение от моего имени."""
    if not connection:
        return "не удалось узнать бизнес-подключение"
    if not connection.get("is_enabled", True):
        return "бизнес-подключение выключено"
    if not has_right(connection, "can_reply"):
        return "у бота нет права отвечать на сообщения (can_reply)"
    if last_incoming_at is not None and now - last_incoming_at > REPLY_WINDOW:
        return "окно 24 часа закрыто: собеседник не писал больше суток"
    return None


def edit_block_reason(connection: Mapping | None, last_incoming_at: datetime | None,
                      sent_at: datetime | None, now: datetime, *,
                      sent_by_bot: bool = False) -> str | None:
    """Почему нельзя исправить сообщение. sent_by_bot — его отправил сам бот от моего имени."""
    reason = reply_block_reason(connection, last_incoming_at, now)
    if reason:
        return reason
    if not sent_by_bot and sent_at is not None and now - sent_at > EDIT_WINDOW:
        return "сообщению больше 48 часов — такие бот править не может"
    return None


def delete_block_reason(connection: Mapping | None) -> str | None:
    """Почему нельзя удалить моё сообщение (команду или голосовое)."""
    if not connection:
        return "не удалось узнать бизнес-подключение"
    if not connection.get("is_enabled", True):
        return "бизнес-подключение выключено"
    if not has_right(connection, "can_delete_all_messages"):
        return "у бота нет права удалять сообщения (can_delete_all_messages)"
    return None


VOICE_SETTING = "voice_to_text"  # ключ в chats.settings и owner_settings.settings


def voice_to_text_enabled(chat_settings: Mapping | None, owner_settings: Mapping | None) -> bool:
    """Заменять моё голосовое текстом? Настройка чата важнее общей; по умолчанию — нет."""
    chat_value = (chat_settings or {}).get(VOICE_SETTING)
    if chat_value is not None:
        return bool(chat_value)
    return bool((owner_settings or {}).get(VOICE_SETTING, False))


def replace_voice_block_reason(connection: Mapping | None, last_incoming_at: datetime | None,
                               now: datetime) -> str | None:
    """Почему моё голосовое нельзя заменить текстом (нужно и отправить текст, и удалить голосовое)."""
    return reply_block_reason(connection, last_incoming_at, now) or delete_block_reason(connection)
