"""Этап 5: моё голосовое → текст. Выбор поведения при открытом и закрытом окне, права, настройки."""

import time
from datetime import datetime, timedelta, timezone

import pytest

from db import repo
from handlers import archive, chat_commands, commands, voice
from services import owner
from services.business import (
    VOICE_SETTING, replace_voice_block_reason, reply_block_reason, voice_to_text_enabled,
)
from telegram.ext import ApplicationHandlerStop

from tests.conftest import (
    CONNECTION_ID, OWNER, OWNER_ID, PEER, PEER_ID, RecordingBot, bot_chat_update, business_update,
    connection_update, make_context, message_dict,
)

NOW = datetime(2026, 11, 11, 12, 0, tzinfo=timezone.utc)
FULL = {"is_enabled": True, "can_reply": True,
        "rights": {"can_reply": True, "can_delete_all_messages": True}}
VOICE = {"file_id": "v", "file_unique_id": "vu", "duration": 5}


# --- Чистые правила ---------------------------------------------------------------

@pytest.mark.parametrize("connection, last_incoming, expected", [
    (FULL, NOW - timedelta(hours=1), None),                      # окно открыто
    (FULL, NOW - timedelta(hours=23, minutes=59), None),
    (FULL, None, None),                                          # неизвестно — пробуем
    (FULL, NOW - timedelta(hours=24, minutes=1), "окно 24 часа закрыто"),
    ({**FULL, "can_reply": False, "rights": {"can_delete_all_messages": True}},
     NOW - timedelta(hours=1), "can_reply"),
    ({**FULL, "rights": {"can_reply": True}}, NOW - timedelta(hours=1), "can_delete_all_messages"),
    ({**FULL, "is_enabled": False}, NOW - timedelta(hours=1), "подключение выключено"),
    (None, NOW, "не удалось узнать"),
])
def test_replace_voice_decision(connection, last_incoming, expected):
    reason = replace_voice_block_reason(connection, last_incoming, NOW)
    assert (reason is None) if expected is None else (expected in reason)


def test_reply_right_from_rights_or_flag():
    assert reply_block_reason({"can_reply": False, "rights": {"can_reply": True}}, None, NOW) is None
    assert reply_block_reason({"can_reply": True, "rights": {}}, None, NOW) is None


@pytest.mark.parametrize("chat, owner_settings, expected", [
    ({}, {}, False), (None, None, False),
    ({}, {VOICE_SETTING: True}, True),
    ({VOICE_SETTING: False}, {VOICE_SETTING: True}, False),  # чат важнее общей настройки
    ({VOICE_SETTING: True}, {}, True),
    ({VOICE_SETTING: True}, {VOICE_SETTING: False}, True),
])
def test_voice_setting_resolution(chat, owner_settings, expected):
    assert voice_to_text_enabled(chat, owner_settings) is expected


# --- Обработчик -------------------------------------------------------------------

@pytest.fixture
def fake_speech(monkeypatch):
    async def fake_transcribe(audio_bytes: bytes) -> str:
        return "перезвоню вечером"

    async def fake_clean(text: str) -> str:
        return "Перезвоню вечером."

    monkeypatch.setattr(voice, "transcribe", fake_transcribe)
    monkeypatch.setattr(voice, "clean_text", fake_clean)


async def setup_chat(pool, bot=None, *, incoming_age_hours: float = 1, enable: str = "global"):
    """Переписка с входящим сообщением нужной давности и включённым режимом."""
    context = make_context(pool, bot)
    date = int(time.time() - incoming_age_hours * 3600)
    await archive.archive_message_handler(
        business_update(message_dict(1, PEER, text="жду звонка", date=date)), context)
    if enable == "global":
        await repo.set_owner_setting(pool, OWNER_ID, VOICE_SETTING, True)
    elif enable == "chat":
        await repo.set_chat_setting(pool, PEER_ID, VOICE_SETTING, True)
    return context


async def send_voice(context, sender=OWNER, message_id: int = 7, **fields):
    update = business_update(message_dict(message_id, sender, voice=VOICE, date=int(time.time()),
                                          **fields))
    await archive.archive_message_handler(update, context)
    await voice.business_voice_handler(update, context)


@pytest.mark.parametrize("enable", ["global", "chat"])
async def test_my_voice_is_replaced_with_text(pool, fake_speech, enable):
    context = await setup_chat(pool, enable=enable)
    await send_voice(context, reply_to_message=message_dict(1, PEER, text="жду звонка"))

    bot = context.bot
    assert bot.sent == [{"chat_id": PEER_ID, "text": "Перезвоню вечером.",
                         "business_connection_id": CONNECTION_ID, "reply_to_message_id": 1}]
    assert bot.deleted == [[7]] and bot.edited == []
    voice_row = await repo.get_message(pool, PEER_ID, 7)
    assert voice_row["transcript"] == "Перезвоню вечером." and voice_row["media_type"] == "voice"
    text_row = await repo.get_message(pool, PEER_ID, 501)
    assert text_row["text"] == "Перезвоню вечером." and text_row["is_outgoing"] is True
    # моё сообщение окно 24 ч не сдвигает
    assert (await repo.get_chat(pool, PEER_ID))["last_incoming_at"] < text_row["date"]


async def test_closed_window_keeps_voice_and_sends_text_to_bot_chat(pool, fake_speech):
    context = await setup_chat(pool, incoming_age_hours=25)
    await send_voice(context)

    bot = context.bot
    assert bot.deleted == [] and len(bot.sent) == 1
    note = bot.sent[0]
    assert note["chat_id"] == OWNER_ID and "business_connection_id" not in note
    assert "Чат «Анна Петрова»" in note["text"] and "окно 24 часа закрыто" in note["text"]
    assert note["text"].endswith("Перезвоню вечером.")
    assert (await repo.get_message(pool, PEER_ID, 7))["transcript"] == "Перезвоню вечером."


@pytest.mark.parametrize("rights, expected", [
    ({"can_reply": True}, "can_delete_all_messages"),
    ({"can_delete_all_messages": True}, "can_reply"),
])
async def test_missing_right_keeps_voice(pool, fake_speech, rights, expected):
    context = await setup_chat(pool, RecordingBot(rights=rights))
    await send_voice(context)

    assert context.bot.deleted == [] and context.bot.texts(PEER_ID) == []
    assert expected in context.bot.texts(OWNER_ID)[0]
    assert "Перезвоню вечером." in context.bot.texts(OWNER_ID)[0]


async def test_telegram_refuses_to_send(pool, fake_speech):
    """Архив считал окно открытым, а Telegram отказал — голосовое не трогаем."""
    bot = RecordingBot()
    context = await setup_chat(pool, bot)
    original = bot.send_message

    async def send_message(**kwargs):
        if kwargs.get("business_connection_id"):
            from telegram.error import BadRequest
            raise BadRequest("Business peer usage missing")
        return await original(**kwargs)

    bot.send_message = send_message
    await send_voice(context)
    assert bot.deleted == []
    assert "Telegram отказал" in bot.texts(OWNER_ID)[0] and "Перезвоню" in bot.texts(OWNER_ID)[0]


async def test_delete_failure_after_send_is_reported(pool, fake_speech):
    context = await setup_chat(pool, RecordingBot(fail=("delete_business_messages",)))
    await send_voice(context)
    assert context.bot.texts(PEER_ID) == ["Перезвоню вечером."]
    assert "голосовое удалить не смог" in context.bot.texts(OWNER_ID)[0]


async def test_mode_off_my_voice_works_as_before(pool, fake_speech):
    context = await setup_chat(pool, enable="none")
    await send_voice(context)

    bot = context.bot
    assert bot.deleted == []
    assert bot.sent[0]["reply_to_message_id"] == 7 and "Распознаю" in bot.sent[0]["text"]
    assert bot.edited[-1]["text"] == "owner надиктовал:\n\n<i>Перезвоню вечером.</i>"


async def test_chat_setting_off_overrides_global(pool, fake_speech):
    context = await setup_chat(pool)
    await repo.set_chat_setting(pool, PEER_ID, VOICE_SETTING, False)
    await send_voice(context)
    assert context.bot.deleted == [] and "надиктовал" in context.bot.edited[-1]["text"]


async def test_peer_voice_is_answered_as_before_even_when_mode_on(pool, fake_speech):
    context = await setup_chat(pool)
    await send_voice(context, PEER)

    bot = context.bot
    assert bot.deleted == []
    assert bot.edited[-1]["text"] == "anna надиктовал:\n\n<i>Перезвоню вечером.</i>"


async def test_foreign_connection_voice_is_ignored(pool, fake_speech, monkeypatch):
    monkeypatch.setenv("OWNER_USER_IDS", str(OWNER_ID + 1))
    context = await setup_chat(pool)
    await send_voice(context, PEER)

    bot = context.bot
    assert bot.sent == [] and bot.edited == [] and bot.deleted == []


async def test_listed_owner_voice_is_answered(pool, fake_speech, monkeypatch):
    monkeypatch.setenv("OWNER_USER_IDS", str(OWNER_ID))
    context = await setup_chat(pool)
    await send_voice(context, PEER)

    assert context.bot.edited[-1]["text"] == "anna надиктовал:\n\n<i>Перезвоню вечером.</i>"


async def test_recognition_failure_keeps_voice(pool, monkeypatch):
    async def broken(audio_bytes: bytes) -> str:
        raise RuntimeError("сервис лежит")

    monkeypatch.setattr(voice, "transcribe", broken)
    context = await setup_chat(pool)
    await send_voice(context)
    assert context.bot.deleted == [] and context.bot.texts(PEER_ID) == []
    assert "не удалось распознать" in context.bot.texts(OWNER_ID)[0]


async def test_empty_recognition_keeps_voice(pool, monkeypatch):
    async def silent(audio_bytes: bytes) -> str:
        return "  "

    monkeypatch.setattr(voice, "transcribe", silent)
    context = await setup_chat(pool)
    await send_voice(context)
    assert context.bot.deleted == [] and "не распознана речь" in context.bot.texts(OWNER_ID)[0]


async def test_long_text_is_sent_in_parts(pool, monkeypatch):
    long_text = ("Слово за слово. " * 400).strip()

    async def fake_transcribe(audio_bytes: bytes) -> str:
        return long_text

    async def same(text: str) -> str:
        return text

    monkeypatch.setattr(voice, "transcribe", fake_transcribe)
    monkeypatch.setattr(voice, "clean_text", same)
    context = await setup_chat(pool)
    await send_voice(context)
    parts = context.bot.texts(PEER_ID)
    assert len(parts) == 2 and all(len(p) <= 4096 for p in parts) and context.bot.deleted == [[7]]


# --- Переключатели ----------------------------------------------------------------

async def test_voice_switch_in_chat(pool):
    context = make_context(pool)
    await archive.archive_message_handler(
        business_update(message_dict(1, PEER, text="привет", date=int(time.time()))), context)

    async def command(text, message_id):
        update = business_update(message_dict(message_id, OWNER, text=text, date=int(time.time())))
        await archive.archive_message_handler(update, context)
        with pytest.raises(ApplicationHandlerStop):
            await chat_commands.business_text_handler(update, context)
        return (await repo.get_chat(pool, PEER_ID))["settings"]

    assert await command(".voice on", 10) == {VOICE_SETTING: True}
    assert await command(".voice off", 11) == {VOICE_SETTING: False}
    assert await command(".voice", 12) == {VOICE_SETTING: False}
    assert await command(".voice auto", 13) == {}
    assert await command(".voice maybe", 14) == {}
    texts = context.bot.texts(OWNER_ID)
    assert "включено" in texts[0] and "выключено" in texts[1] and "выключено" in texts[2]
    assert "как в общей настройке" in texts[3] and "Нужно on или off" in texts[4]
    assert context.bot.deleted == [[10], [11], [12], [13], [14]]


async def test_voice_switch_in_bot_chat(pool):
    context = make_context(pool)
    await owner.remember_connection(connection_update().business_connection, pool)
    for text in ("/voice", "/voice on", "/voice", "/voice off", "/voice хз"):
        await commands.voice_handler(bot_chat_update(text), context)

    texts = context.bot.texts(OWNER_ID)
    assert "выключено" in texts[0] and "включено" in texts[1] and "включено" in texts[2]
    assert "выключено" in texts[3] and "Нужно on или off" in texts[4]
    assert await repo.get_owner_settings(pool, OWNER_ID) == {VOICE_SETTING: False}
    assert await repo.get_owner_settings(pool, PEER_ID) == {}

    await commands.voice_handler(bot_chat_update("/voice on", PEER), context)  # не владелец
    assert await repo.get_owner_settings(pool, PEER_ID) == {}
