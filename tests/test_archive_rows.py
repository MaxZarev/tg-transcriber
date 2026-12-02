"""Разбор обновлений Telegram в строки базы (база не нужна)."""

from datetime import datetime, timezone

from services.archive_rows import chat_row, connection_row, media_info, message_row, user_row
from telegram import BusinessConnection

from tests.conftest import (
    CONNECTION_ID, OWNER, OWNER_ID, PEER, PEER_ID, T0, business_update, connection_dict,
    message_dict,
)


def test_incoming_text_message():
    msg = business_update(message_dict(10, text="Привет!")).business_message
    row = message_row(msg, OWNER_ID)

    assert row["chat_id"] == PEER_ID
    assert row["message_id"] == 10
    assert row["business_connection_id"] == CONNECTION_ID
    assert row["from_user_id"] == PEER_ID
    assert row["is_outgoing"] is False
    assert row["date"] == datetime.fromtimestamp(T0, tz=timezone.utc)
    assert row["edit_date"] is None
    assert row["text"] == "Привет!"
    assert row["media_type"] is None and row["file_id"] is None
    assert row["source"] == "bot"
    assert row["raw"]["message_id"] == 10 and row["raw"]["text"] == "Привет!"


def test_outgoing_is_message_from_connection_owner():
    msg = business_update(message_dict(11, OWNER, text="Отвечаю")).business_message
    assert message_row(msg, OWNER_ID)["is_outgoing"] is True


def test_outgoing_without_known_owner_falls_back_to_chat_id():
    mine = business_update(message_dict(11, OWNER, text="моё")).business_message
    theirs = business_update(message_dict(12, text="чужое")).business_message
    assert message_row(mine, None)["is_outgoing"] is True
    assert message_row(theirs, None)["is_outgoing"] is False


def test_voice_message():
    msg = business_update(message_dict(
        12, voice={"file_id": "voice-file", "file_unique_id": "voice-uniq", "duration": 42},
    )).business_message
    row = message_row(msg, OWNER_ID)
    assert (row["media_type"], row["file_id"], row["file_unique_id"], row["duration"]) == (
        "voice", "voice-file", "voice-uniq", 42)
    assert row["text"] is None


def test_photo_with_caption_takes_largest_size():
    msg = business_update(message_dict(
        13, caption="Смотри",
        photo=[
            {"file_id": "small", "file_unique_id": "s", "width": 90, "height": 90},
            {"file_id": "big", "file_unique_id": "b", "width": 1280, "height": 1280},
        ],
    )).business_message
    row = message_row(msg, OWNER_ID)
    assert (row["media_type"], row["file_id"], row["caption"]) == ("photo", "big", "Смотри")
    assert row["duration"] is None


def test_animation_is_not_reported_as_document():
    gif = {"file_id": "gif", "file_unique_id": "g", "width": 10, "height": 10, "duration": 3}
    msg = business_update(message_dict(
        14, animation=gif, document={"file_id": "gif", "file_unique_id": "g"},
    )).business_message
    assert media_info(msg)["media_type"] == "animation"


def test_media_without_file_keeps_only_type():
    msg = business_update(message_dict(
        15, location={"latitude": 55.75, "longitude": 37.61},
    )).business_message
    assert media_info(msg) == {
        "media_type": "location", "file_id": None, "file_unique_id": None, "duration": None,
    }


def test_reply_edit_date_and_business_bot():
    msg = business_update(message_dict(
        16, OWNER, text="Исправлено", edit_date=T0 + 60,
        reply_to_message=message_dict(10, text="Привет!"),
        sender_business_bot={"id": 999, "is_bot": True, "first_name": "Бот"},
    ), edited=True).edited_business_message
    row = message_row(msg, OWNER_ID)
    assert row["reply_to_message_id"] == 10
    assert row["edit_date"] == datetime.fromtimestamp(T0 + 60, tz=timezone.utc)
    assert row["sender_business_bot_id"] == 999
    assert row["is_outgoing"] is True


def test_user_and_chat_rows():
    msg = business_update(message_dict(17, text="x")).business_message
    assert user_row(msg.from_user) == {
        "id": PEER_ID, "is_bot": False, "first_name": "Анна", "last_name": "Петрова",
        "username": "anna",
    }
    assert chat_row(msg.chat, CONNECTION_ID) == {
        "id": PEER_ID, "type": "private", "title": None, "username": "anna",
        "first_name": "Анна", "last_name": "Петрова", "business_connection_id": CONNECTION_ID,
    }


def test_connection_row_with_rights():
    connection = BusinessConnection.de_json(
        connection_dict(rights={"can_reply": True, "can_delete_all_messages": True}), None)
    row = connection_row(connection)
    assert row["id"] == CONNECTION_ID
    assert row["user_id"] == OWNER["id"]
    assert row["user_chat_id"] == OWNER["id"]
    assert row["is_enabled"] is True
    assert row["can_reply"] is True
    assert row["rights"]["can_delete_all_messages"] is True


def test_connection_row_without_rights():
    row = connection_row(BusinessConnection.de_json(connection_dict(is_enabled=False), None))
    assert row["can_reply"] is False and row["rights"] == {} and row["is_enabled"] is False


def test_message_sent_by_bot_on_my_behalf_is_outgoing():
    """Сообщение, отправленное ботом от моего имени, — моё, кто бы ни значился отправителем."""
    data = message_dict(9, PEER, text="автоответ",
                        sender_business_bot={"id": 999, "is_bot": True, "first_name": "Бот"})
    msg = business_update(data).business_message
    assert message_row(msg, OWNER_ID)["is_outgoing"] is True
    assert message_row(msg, None)["is_outgoing"] is True
