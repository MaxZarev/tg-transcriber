"""Разбор объектов Telegram (PTB) в строки для базы. Чистые функции, без обращений к сети и базе."""

from telegram import BusinessConnection, Chat, Message, User

# Вложения с файлом: порядок важен — у GIF заполнены и animation, и document.
_FILE_MEDIA = ("voice", "video_note", "audio", "animation", "video", "sticker", "document")
# Вложения без файла: храним только тип.
_OTHER_MEDIA = (
    "contact", "venue", "location", "poll", "dice", "game", "invoice", "story",
    "paid_media", "checklist",
)


def user_row(user: User) -> dict:
    return {
        "id": user.id,
        "is_bot": bool(user.is_bot),
        "first_name": user.first_name,
        "last_name": user.last_name,
        "username": user.username,
    }


def chat_row(chat: Chat, business_connection_id: str | None = None) -> dict:
    return {
        "id": chat.id,
        "type": str(chat.type),
        "title": chat.title,
        "username": chat.username,
        "first_name": chat.first_name,
        "last_name": chat.last_name,
        "business_connection_id": business_connection_id,
    }


def media_info(msg: Message) -> dict:
    """Тип вложения, file_id, file_unique_id и длительность (чего нет — None)."""
    info = {"media_type": None, "file_id": None, "file_unique_id": None, "duration": None}
    if msg.photo:
        largest = msg.photo[-1]
        info.update(media_type="photo", file_id=largest.file_id,
                    file_unique_id=largest.file_unique_id)
        return info
    for kind in _FILE_MEDIA:
        media = getattr(msg, kind, None)
        if media is not None:
            # Через to_dict: атрибут duration в PTB переезжает с int на timedelta
            duration = media.to_dict().get("duration")
            if duration is not None:
                duration = int(duration)
            info.update(media_type=kind, file_id=media.file_id,
                        file_unique_id=media.file_unique_id, duration=duration)
            return info
    for kind in _OTHER_MEDIA:
        if getattr(msg, kind, None) is not None:
            info["media_type"] = kind
            return info
    return info


def is_outgoing(msg: Message, owner_id: int | None) -> bool:
    """Моё (владельца) сообщение?

    Если владелец подключения неизвестен (Telegram не ответил), определяем по чату:
    в личной переписке id чата равен id собеседника, значит всё, что не от него, — моё.
    """
    if msg.sender_business_bot is not None:
        return True  # бот отправил его от моего имени
    if msg.from_user is None:
        return False
    if owner_id is not None:
        return msg.from_user.id == owner_id
    return msg.from_user.id != msg.chat.id


def message_row(msg: Message, owner_id: int | None, source: str = "bot") -> dict:
    """Строка таблицы messages из сообщения Telegram. owner_id — владелец бизнес-подключения."""
    reply = msg.reply_to_message
    bot = msg.sender_business_bot
    return {
        "chat_id": msg.chat.id,
        "message_id": msg.message_id,
        "business_connection_id": msg.business_connection_id,
        "from_user_id": msg.from_user.id if msg.from_user else None,
        "sender_business_bot_id": bot.id if bot else None,
        "is_outgoing": is_outgoing(msg, owner_id),
        "date": msg.date,
        "edit_date": msg.edit_date,
        "text": msg.text,
        "caption": msg.caption,
        **media_info(msg),
        "reply_to_message_id": reply.message_id if reply else None,
        "source": source,
        "raw": msg.to_dict(),
    }


def connection_row(connection: BusinessConnection) -> dict:
    rights = connection.rights.to_dict() if connection.rights else {}
    return {
        "id": connection.id,
        "user_id": connection.user.id,
        "user_chat_id": connection.user_chat_id,
        "is_enabled": bool(connection.is_enabled),
        "can_reply": bool(rights.get("can_reply", False)),
        "rights": rights,
        "date": connection.date,
    }
