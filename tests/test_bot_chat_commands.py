"""Команды в чате бота: только владелец, поиск, список чатов, выгрузка, шаблоны."""

import time

import pytest
from telegram import Update

import main
from db import repo
from handlers import archive, commands
from services import owner

from tests.conftest import (
    CONNECTION_ID, OWNER, OWNER_ID, PEER, PEER_ID, ReadyDatabase, RecordingBot, bot_chat_update,
    business_update, connection_update, make_context, message_dict, user_dict,
)

STRANGER = user_dict(3003, "Чужой", username="stranger")


@pytest.fixture
async def context(pool):
    """Владелец известен, в архиве короткая переписка с Анной."""
    ctx = make_context(pool)
    await owner.remember_connection(connection_update().business_connection, pool)
    now = int(time.time())
    for i, (sender, text) in enumerate([(PEER, "Пришлите договор"), (OWNER, "Отправил договор"),
                                        (PEER, "Спасибо")], start=1):
        await archive.archive_message_handler(
            business_update(message_dict(i, sender, text=text, date=now - 100 + i)), ctx)
    return ctx


def replies(ctx) -> list[str]:
    return ctx.bot.texts(OWNER_ID)


@pytest.mark.parametrize("handler, text", [
    (commands.chats_handler, "/chats"), (commands.find_handler, "/find договор"),
    (commands.export_handler, "/export анна"), (commands.templates_handler, "/templates"),
    (commands.templates_handler, "/templates add x секрет"), (commands.help_handler, "/help"),
])
async def test_stranger_gets_nothing(context, handler, text):
    await handler(bot_chat_update(text, STRANGER), context)
    await handler(bot_chat_update(text, PEER), context)                     # собеседник — не владелец
    await handler(bot_chat_update(text, OWNER, chat_type="group"), context)  # владелец, но в группе
    await handler(bot_chat_update(text, {**OWNER, "is_bot": True}), context)
    assert context.bot.sent == [] and context.bot.documents == []
    assert await repo.list_templates(context.bot_data["db"]._pool, STRANGER["id"]) == []


async def test_whitelist_blocks_connected_stranger(context, monkeypatch):
    monkeypatch.setenv("OWNER_USER_IDS", "555")
    await commands.chats_handler(bot_chat_update("/chats"), context)
    await commands.start_handler(bot_chat_update("/start"), context)
    assert context.bot.sent == []


async def test_start(context):
    await commands.start_handler(bot_chat_update("/start"), context)
    assert "/find" in replies(context)[0]

    await commands.start_handler(bot_chat_update("/start", STRANGER), context)
    hint = context.bot.texts(STRANGER["id"])[0]
    assert "Telegram для бизнеса" in hint and "/find" not in hint


async def test_chats_lists_recent(context):
    await commands.chats_handler(bot_chat_update("/chats"), context)
    text = replies(context)[0]
    assert "Анна Петрова (@anna) — id 2002, сообщений: 3" in text


async def test_find_shows_snippets(context):
    await commands.find_handler(bot_chat_update("/find договоры"), context)  # форма слова другая
    text = replies(context)[0]
    assert "Анна Петрова" in text and "«договор»" in text
    assert "· я" in text and "· собеседник" in text

    await commands.find_handler(bot_chat_update("/find бегемот"), context)
    assert "ничего не нашлось" in replies(context)[1]
    await commands.find_handler(bot_chat_update("/find"), context)
    assert "Что искать" in replies(context)[2]


@pytest.mark.parametrize("query", ["2002", "@anna", "анна", "Петрова"])
async def test_export_by_id_username_or_name(context, query):
    await commands.export_handler(bot_chat_update(f"/export {query} all txt"), context)
    doc = context.bot.documents[0]
    assert doc["chat_id"] == OWNER_ID and doc["document"].filename.endswith(".txt")
    assert "Анна: Пришлите договор" in doc["document"].input_file_content.decode()
    assert "вся переписка, сообщений: 3" in doc["caption"]


async def test_export_problems(context, pool):
    await repo.upsert_chat(pool, {"id": 4004, "type": "private", "first_name": "Анна",
                                  "last_name": "Иванова", "business_connection_id": CONNECTION_ID})
    for text in ("/export", "/export 999", "/export бегемот", "/export анна", "/export петрова 1h"):
        await commands.export_handler(bot_chat_update(text), context)
    await pool.execute("UPDATE messages SET date = date - interval '2 hours'")
    await commands.export_handler(bot_chat_update("/export петрова 1h"), context)

    out = replies(context)
    assert "Формат: /export" in out[0]
    assert "id 999 в архиве нет" in out[1]
    assert "не нашёлся" in out[2]
    assert "несколько чатов" in out[3] and "id 4004" in out[3] and "id 2002" in out[3]
    assert "нет сообщений (за 1 ч)" in out[4]
    assert len(context.bot.documents) == 1  # петрова 1h, пока сообщения были свежими


async def test_templates_add_list_update_delete(context, pool):
    for text in ("/templates", "/templates add Реквизиты ИНН 123\nКПП 456",
                 "/templates add реквизиты ИНН 999", "/templates", "/templates add пусто",
                 "/templates del реквизиты", "/templates del реквизиты", "/templates что"):
        await commands.templates_handler(bot_chat_update(text), context)

    out = replies(context)
    assert "Шаблонов пока нет" in out[0]
    assert "«Реквизиты» добавлен" in out[1] and "«реквизиты» обновлён" in out[2]
    assert "ИНН 999" in out[3]
    assert "Формат: /templates add" in out[4]
    assert "удалён" in out[5] and "нет" in out[6] and "Формат" in out[7]
    assert await repo.list_templates(pool, OWNER_ID) == []


async def test_template_text_keeps_line_breaks(context, pool):
    await commands.templates_handler(
        bot_chat_update("/templates add адрес Москва,\nул. Ленина, 1"), context)
    assert (await repo.get_template(pool, "АДРЕС", OWNER_ID))["text"] == "Москва,\nул. Ленина, 1"


async def test_owner_sees_only_own_chats_without_whitelist(context, pool):
    """Бота подключил второй человек: в его чате бота — только его переписки."""
    await owner.remember_connection(
        connection_update(connection_id="conn-2", user=STRANGER).business_connection, pool)
    await repo.save_message(
        pool, {"chat_id": 5005, "message_id": 1, "date": (await repo.get_message(pool, PEER_ID, 1))["date"],
               "text": "чужой договор", "business_connection_id": "conn-2"},
        chat={"id": 5005, "type": "private", "first_name": "Борис", "business_connection_id": "conn-2"})

    await commands.chats_handler(bot_chat_update("/chats", STRANGER), context)
    await commands.find_handler(bot_chat_update("/find договор", STRANGER), context)
    await commands.export_handler(bot_chat_update("/export 2002 all", STRANGER), context)
    await commands.export_handler(bot_chat_update("/export анна all", STRANGER), context)
    theirs = context.bot.texts(STRANGER["id"])
    assert "Борис" in theirs[0] and "Анна" not in theirs[0]
    assert "Борис" in theirs[1] and "Анна" not in theirs[1]
    assert "в архиве нет" in theirs[2] and "не нашёлся" in theirs[3]
    assert context.bot.documents == []

    await commands.chats_handler(bot_chat_update("/chats"), context)
    assert "Анна" in replies(context)[0] and "Борис" not in replies(context)[0]


async def test_whitelisted_owner_sees_whole_archive(context, pool, monkeypatch):
    monkeypatch.setenv("OWNER_USER_IDS", str(OWNER_ID))
    await repo.save_message(  # чат, догруженный юзерботом: без бизнес-подключения
        pool, {"chat_id": -100777, "message_id": 1, "source": "userbot",
               "date": (await repo.get_message(pool, PEER_ID, 1))["date"], "text": "договор в группе"},
        chat={"id": -100777, "type": "supergroup", "title": "Рабочая группа"})
    await commands.find_handler(bot_chat_update("/find договор"), context)
    assert "Рабочая группа" in replies(context)[0]


async def test_archive_off_and_internal_error(monkeypatch):
    ctx = make_context(None)
    await owner.remember_connection(connection_update().business_connection)
    await commands.chats_handler(bot_chat_update("/chats"), ctx)
    await commands.help_handler(bot_chat_update("/help"), ctx)
    assert "Архив выключен" in replies(ctx)[0] and "/find" in replies(ctx)[1]


async def test_application_routes_bot_chat_commands(context, pool, monkeypatch):
    app = main.build_application("123456:TEST-TOKEN")
    app.bot_data[archive.DB_KEY] = ReadyDatabase(pool)
    app._initialized = True
    bot = RecordingBot()
    monkeypatch.setattr(type(app), "bot", property(lambda self: bot))

    await app.process_update(bot_chat_update("/chats", bot=bot))
    await app.process_update(bot_chat_update("/subscribe", bot=bot))  # команды больше нет
    await app.process_update(bot_chat_update("/chats", STRANGER, bot=bot))
    # «/chats» в бизнес-переписке — обычное сообщение, а не команда чата бота
    await app.process_update(business_update(message_dict(
        60, OWNER, text="/chats", date=int(time.time()),
        entities=[{"type": "bot_command", "offset": 0, "length": 6}])))
    edited = bot_chat_update("/chats", bot=bot).to_dict()
    edited["edited_message"] = edited.pop("message")
    await app.process_update(Update.de_json(edited, bot))            # правка сообщения — не команда

    assert len(bot.sent) == 1 and "Анна Петрова" in bot.sent[0]["text"]
