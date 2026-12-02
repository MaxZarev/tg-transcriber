"""Помощник «это владелец?»: команды выполняются только для владельца подключения."""

from telegram import Update

from db import repo
from services import owner

from tests.conftest import (
    CONNECTION_ID, OWNER, OWNER_ID, PEER, PEER_ID, FakeBot, business_update, connection_dict,
    connection_update, message_dict,
)


def private_message(sender: dict, chat_type: str = "private"):
    chat = {"id": sender["id"], "type": chat_type, "first_name": sender["first_name"]}
    if chat_type != "private":
        chat = {"id": -100500, "type": chat_type, "title": "Группа"}
    return Update.de_json({"update_id": 1, "message": {
        "message_id": 1, "date": 1, "chat": chat, "from": sender, "text": "/find договор",
    }}, None).message


def bot_with_connection() -> FakeBot:
    return FakeBot({CONNECTION_ID: connection_dict(rights={"can_reply": True})})


async def test_business_message_from_owner_and_from_peer():
    bot = bot_with_connection()
    mine = business_update(message_dict(1, OWNER, text=".export 7d")).business_message
    theirs = business_update(message_dict(2, PEER, text=".export 7d")).business_message

    assert await owner.is_owner(mine, bot) is True
    assert await owner.is_owner(theirs, bot) is False
    assert bot.calls == 1  # второй раз владелец взят из памяти


async def test_unknown_connection_means_not_owner():
    bot = FakeBot()  # Telegram не знает такого подключения
    mine = business_update(message_dict(1, OWNER, text=".export")).business_message
    assert await owner.is_owner(mine, bot) is False
    assert await owner.get_owner_id(bot, CONNECTION_ID) is None


async def test_private_chat_without_known_connections():
    assert await owner.is_owner(private_message(OWNER), FakeBot()) is False


async def test_private_chat_owner_known_from_memory():
    await owner.remember_connection(connection_update().business_connection)

    assert await owner.is_owner(private_message(OWNER), FakeBot()) is True
    assert await owner.is_owner(private_message(PEER), FakeBot()) is False


async def test_group_message_is_never_owner():
    await owner.remember_connection(connection_update().business_connection)
    assert await owner.is_owner(private_message(OWNER, "supergroup"), FakeBot()) is False


async def test_message_without_sender_is_not_owner():
    msg = Update.de_json({"update_id": 1, "message": {
        "message_id": 1, "date": 1, "chat": {"id": OWNER_ID, "type": "private"}, "text": "x",
    }}, None).message
    assert await owner.is_owner(msg, FakeBot()) is False


async def test_whitelist_limits_owners(monkeypatch):
    await owner.remember_connection(connection_update().business_connection)
    mine = business_update(message_dict(1, OWNER, text=".export")).business_message

    monkeypatch.setenv("OWNER_USER_IDS", "555, 777")
    assert await owner.is_owner(mine, FakeBot()) is False
    assert await owner.is_owner(private_message(OWNER), FakeBot()) is False

    monkeypatch.setenv("OWNER_USER_IDS", f"555,{OWNER_ID}")
    assert await owner.is_owner(mine, FakeBot()) is True
    assert await owner.is_owner(private_message(OWNER), FakeBot()) is True


async def test_owner_is_saved_to_table_and_read_back(pool):
    bot = bot_with_connection()
    assert await owner.get_owner_id(bot, CONNECTION_ID, pool) == OWNER_ID

    saved = await repo.get_business_connection(pool, CONNECTION_ID)
    assert saved["user_id"] == OWNER_ID and saved["can_reply"] is True

    # после перезапуска (память пуста) владелец берётся из таблицы, без запроса к Telegram
    owner.clear_cache()
    offline_bot = FakeBot()
    assert await owner.get_owner_id(offline_bot, CONNECTION_ID, pool) == OWNER_ID
    assert offline_bot.calls == 0


async def test_private_chat_owner_known_from_table(pool):
    await owner.remember_connection(connection_update().business_connection, pool)
    owner.clear_cache()

    assert await owner.is_owner(private_message(OWNER), FakeBot(), pool) is True
    assert await owner.is_owner(private_message(PEER), FakeBot(), pool) is False
    assert PEER_ID != OWNER_ID
