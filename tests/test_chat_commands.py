"""Команды владельца в переписке: только владелец, удаление команды, ответы в чат бота."""

import time
from datetime import datetime, timedelta, timezone

import pytest
from telegram.ext import ApplicationHandlerStop

import main
from db import repo
from handlers import archive, chat_commands
from services import llm, owner

from tests.conftest import (
    CONNECTION_ID, OWNER, OWNER_ID, PEER, PEER_ID, ReadyDatabase, RecordingBot, business_update,
    connection_update, make_context, message_dict,
)


def now_ts() -> int:
    return int(time.time())


async def run(update, context) -> bool:
    """Архив (группа -1), затем обработчик команд. True — команда выполнена (обработка остановлена)."""
    await archive.archive_message_handler(update, context)
    try:
        await chat_commands.business_text_handler(update, context)
    except ApplicationHandlerStop:
        return True
    return False


async def seed_dialog(context, count: int = 3) -> None:
    """Свежая переписка: входящее и мои сообщения — окно 24 ч открыто."""
    for i in range(1, count + 1):
        sender = PEER if i % 2 else OWNER
        await archive.archive_message_handler(
            business_update(message_dict(i, sender, text=f"сообщение {i}", date=now_ts() - 60 + i)),
            context)


def owner_command(text: str, message_id: int = 50, **fields):
    return business_update(message_dict(message_id, OWNER, text=text, date=now_ts(), **fields))


@pytest.fixture
def fake_llm(monkeypatch):
    calls = {"fix": [], "sum": []}

    async def fix_text(text):
        calls["fix"].append(text)
        return text.replace("превет", "привет").replace("Превет", "Привет")

    async def summarize(dialog, chat_name):
        calls["sum"].append(dialog)
        return "— договорились созвониться"

    monkeypatch.setattr(llm, "fix_text", fix_text)
    monkeypatch.setattr(llm, "summarize", summarize)
    return calls


# --- Владелец и только владелец -------------------------------------------------

@pytest.mark.parametrize("text", [".export all", ".help", ".sum", ".t реквизиты", ".fix",
                                  ".voice on", "превет !!"])
async def test_peer_command_is_just_a_message(pool, fake_llm, text):
    context = make_context(pool)
    await seed_dialog(context)
    await repo.save_template(pool, "реквизиты", "ИНН 123", OWNER_ID)

    handled = await run(business_update(message_dict(50, PEER, text=text, date=now_ts())), context)

    bot = context.bot
    assert handled is False
    assert (bot.sent, bot.documents, bot.edited, bot.deleted) == ([], [], [], [])
    assert fake_llm == {"fix": [], "sum": []}
    assert (await repo.get_message(pool, PEER_ID, 50))["text"] == text  # в архиве как обычное


async def test_whitelist_blocks_other_owner(pool, monkeypatch):
    monkeypatch.setenv("OWNER_USER_IDS", "555")
    context = make_context(pool)
    assert await run(owner_command(".help"), context) is False
    assert context.bot.sent == [] and context.bot.deleted == []


async def test_unknown_connection_means_no_command():
    bot = RecordingBot()
    bot.connections = {}  # Telegram не отдаёт подключение
    context = make_context(None, bot)
    assert await run(owner_command(".help"), context) is False
    assert bot.sent == [] and bot.deleted == []


async def test_bot_messages_and_non_commands_are_skipped(pool):
    context = make_context(pool)
    by_bot = message_dict(50, OWNER, text=".help", date=now_ts(),
                          sender_business_bot={"id": 999, "is_bot": True, "first_name": "Бот"})
    assert await run(business_update(by_bot), context) is False
    assert await run(owner_command("обычное сообщение"), context) is False
    assert await run(owner_command(".env лежит в корне"), context) is False
    assert context.bot.sent == [] and context.bot.deleted == []


# --- .help и удаление команды -----------------------------------------------------

async def test_help_goes_to_bot_chat_and_command_is_deleted(pool):
    context = make_context(pool)
    assert await run(owner_command(".help"), context) is True

    assert context.bot.deleted == [[50]]
    assert len(context.bot.sent) == 1 and context.bot.sent[0]["chat_id"] == OWNER_ID
    assert ".export" in context.bot.sent[0]["text"]
    assert "business_connection_id" not in context.bot.sent[0]  # не в переписку


async def test_help_works_without_archive():
    context = make_context(None)
    assert await run(owner_command(".help"), context) is True
    assert context.bot.deleted == [[50]] and len(context.bot.texts(OWNER_ID)) == 1


async def test_no_delete_right_is_reported(pool):
    context = make_context(pool, RecordingBot(rights={"can_reply": True}))
    assert await run(owner_command(".help"), context) is True

    texts = context.bot.texts(OWNER_ID)
    assert context.bot.deleted == []
    assert "не смог удалить команду" in texts[0] and "can_delete_all_messages" in texts[0]
    assert "Чат «Анна Петрова»" in texts[0]
    assert ".export" in texts[1]


async def test_delete_refused_by_telegram_is_reported(pool):
    context = make_context(pool, RecordingBot(fail=("delete_business_messages",)))
    assert await run(owner_command(".help"), context) is True
    assert "Telegram отказал" in context.bot.texts(OWNER_ID)[0]


# --- .export ----------------------------------------------------------------------

async def test_export_sends_file_to_bot_chat(pool):
    context = make_context(pool)
    await seed_dialog(context)
    assert await run(owner_command(".export 7d txt"), context) is True

    bot = context.bot
    assert bot.deleted == [[50]] and bot.sent == []
    doc = bot.documents[0]
    assert doc["chat_id"] == OWNER_ID and "business_connection_id" not in doc
    assert doc["document"].filename.endswith("_7d_" + f"{datetime.now(timezone(timedelta(hours=3))):%Y-%m-%d}.txt")
    body = doc["document"].input_file_content.decode()
    assert "Анна: сообщение 1" in body and "я: сообщение 2" in body
    assert "сообщений: 3" in doc["caption"] and ".export" not in body  # сама команда не входит


async def test_export_hides_deleted_command(pool):
    context = make_context(pool)
    await seed_dialog(context)
    update = owner_command(".export")
    await archive.archive_message_handler(update, context)
    await repo.mark_deleted(pool, PEER_ID, [50])  # как после обновления об удалении
    with pytest.raises(ApplicationHandlerStop):
        await chat_commands.business_text_handler(update, context)

    doc = context.bot.documents[0]
    assert doc["document"].filename.endswith(".md") and "сообщений: 3" in doc["caption"]
    assert ".export" not in doc["document"].input_file_content.decode()


async def test_export_bad_argument_and_no_archive(pool):
    context = make_context(pool)
    assert await run(owner_command(".export pdf"), context) is True
    assert "Не понял «pdf»" in context.bot.texts(OWNER_ID)[0] and context.bot.deleted == [[50]]

    off = make_context(None)
    assert await run(owner_command(".export"), off) is True
    assert "архив выключен" in off.bot.texts(OWNER_ID)[0] and off.bot.documents == []


# --- .sum -------------------------------------------------------------------------

async def test_sum_sends_summary_and_trims_old(pool, fake_llm, monkeypatch):
    context = make_context(pool)
    await seed_dialog(context, count=6)
    monkeypatch.setattr(llm, "SUM_MAX_CHARS", 90)  # влезают только две последние строки
    assert await run(owner_command(".sum 1d"), context) is True

    dialog = fake_llm["sum"][0]
    assert "сообщение 6" in dialog and "сообщение 1" not in dialog
    assert ".sum" not in dialog
    text = context.bot.texts(OWNER_ID)[0]
    assert "выжимка, за 1 дн." in text and "вошли последние" in text
    assert text.endswith("— договорились созвониться")


async def test_sum_llm_failure_is_reported(pool, monkeypatch):
    async def broken(dialog, chat_name):
        raise llm.LLMError("сервис правки недоступен (APIConnectionError)")

    monkeypatch.setattr(llm, "summarize", broken)
    context = make_context(pool)
    await seed_dialog(context)
    assert await run(owner_command(".sum"), context) is True
    assert "выжимка не получилась" in context.bot.texts(OWNER_ID)[0]


# --- .t ---------------------------------------------------------------------------

async def test_template_replaces_command_message(pool):
    context = make_context(pool)
    await seed_dialog(context)
    await repo.save_template(pool, "Реквизиты", "{name}, ИНН 123", OWNER_ID)
    assert await run(owner_command(".t реквизиты"), context) is True

    bot = context.bot
    assert bot.deleted == [] and bot.sent == []  # правим, а не удаляем и не шлём новое
    assert bot.edited == [{"chat_id": PEER_ID, "message_id": 50, "text": "Анна, ИНН 123",
                           "business_connection_id": CONNECTION_ID, "entities": None}]
    saved = await repo.get_message(pool, PEER_ID, 50)
    assert saved["text"] == "Анна, ИНН 123" and saved["is_outgoing"] is True
    assert [v["text"] for v in await repo.get_message_versions(pool, PEER_ID, 50)] == [".t реквизиты"]
    assert (await repo.get_chat(pool, PEER_ID))["last_incoming_at"] < saved["date"]


async def test_unknown_template_is_reported_and_command_deleted(pool):
    context = make_context(pool)
    await repo.save_template(pool, "адрес", "Москва", OWNER_ID)
    assert await run(owner_command(".t реквизиты"), context) is True

    assert context.bot.edited == [] and context.bot.deleted == [[50]]
    text = context.bot.texts(OWNER_ID)[0]
    assert "нет шаблона «реквизиты»" in text and "адрес" in text


async def test_template_of_other_owner_is_invisible(pool):
    context = make_context(pool)
    await repo.save_template(pool, "реквизиты", "чужой секрет", 777)
    assert await run(owner_command(".t реквизиты"), context) is True
    assert context.bot.edited == []
    assert "чужой секрет" not in " ".join(context.bot.texts(OWNER_ID))


async def test_template_with_closed_window(pool):
    context = make_context(pool)
    old = now_ts() - 25 * 3600
    await archive.archive_message_handler(
        business_update(message_dict(1, PEER, text="давно", date=old)), context)
    await repo.save_template(pool, "реквизиты", "ИНН 123", OWNER_ID)
    assert await run(owner_command(".t реквизиты"), context) is True

    assert context.bot.edited == [] and context.bot.deleted == [[50]]
    assert "окно 24 часа закрыто" in context.bot.texts(OWNER_ID)[0]


async def test_template_without_reply_right_and_telegram_refusal(pool):
    await repo.upsert_chat(pool, {"id": PEER_ID, "type": "private"})
    await repo.save_template(pool, "реквизиты", "ИНН 123", OWNER_ID)

    context = make_context(pool, RecordingBot(rights={"can_delete_all_messages": True}))
    assert await run(owner_command(".t реквизиты"), context) is True
    assert context.bot.edited == [] and "can_reply" in context.bot.texts(OWNER_ID)[0]

    owner.clear_cache()
    await pool.execute("DELETE FROM business_connections")
    context = make_context(pool, RecordingBot(fail=("edit_message_text",)))
    assert await run(owner_command(".t реквизиты", 51), context) is True
    assert context.bot.deleted == [[51]] and "Telegram отказал" in context.bot.texts(OWNER_ID)[0]


# --- .fix и метка !! --------------------------------------------------------------

def reply_to(message_id: int, sender: dict, text: str, date: int | None = None, **fields) -> dict:
    return message_dict(message_id, sender, text=text, date=date or now_ts() - 30, **fields)


async def test_fix_edits_my_replied_message(pool, fake_llm):
    context = make_context(pool)
    await seed_dialog(context)
    target = reply_to(2, OWNER, "превет, как дела")
    await archive.archive_message_handler(business_update(target), context)
    assert await run(owner_command(".fix", reply_to_message=target), context) is True

    bot = context.bot
    assert bot.deleted == [[50]] and fake_llm["fix"] == ["превет, как дела"]
    assert bot.edited[0]["message_id"] == 2 and bot.edited[0]["text"] == "привет, как дела"
    assert bot.edited[0]["business_connection_id"] == CONNECTION_ID
    assert bot.sent == []  # успех — молча
    assert (await repo.get_message(pool, PEER_ID, 2))["text"] == "привет, как дела"
    assert [v["text"] for v in await repo.get_message_versions(pool, PEER_ID, 2)][-1] == "превет, как дела"


async def test_fix_caption(pool, fake_llm):
    context = make_context(pool)
    target = message_dict(2, OWNER, caption="превет", date=now_ts(),
                          photo=[{"file_id": "p", "file_unique_id": "pu", "width": 1, "height": 1}])
    assert await run(owner_command(".fix", reply_to_message=target), context) is True
    assert context.bot.edited[0]["caption"] == "привет"


@pytest.mark.parametrize("target, expected", [
    (None, "ответом на своё сообщение"),
    (reply_to(2, PEER, "превет"), "только свои сообщения"),
    (reply_to(2, OWNER, "превет", date=int(time.time()) - 49 * 3600), "больше 48 часов"),
    (reply_to(2, OWNER, "привет"), "ошибок в сообщении не нашёл"),
    (reply_to(2, OWNER, "превет", entities=[{"type": "bold", "offset": 0, "length": 6}]),
     "есть оформление"),
    (message_dict(2, OWNER, sticker={"file_id": "s", "file_unique_id": "su", "width": 1,
                                     "height": 1, "is_animated": False, "is_video": False,
                                     "type": "regular"}), "нет текста"),
])
async def test_fix_refusals(pool, fake_llm, target, expected):
    context = make_context(pool)
    fields = {"reply_to_message": target} if target else {}
    assert await run(owner_command(".fix", **fields), context) is True

    assert context.bot.edited == [] and context.bot.deleted == [[50]]
    assert expected in context.bot.texts(OWNER_ID)[0]


async def test_fix_llm_failure_keeps_message(pool, monkeypatch):
    async def broken(text):
        raise llm.LLMError("модель вернула не правку, а другой текст")

    monkeypatch.setattr(llm, "fix_text", broken)
    context = make_context(pool)
    assert await run(owner_command(".fix", reply_to_message=reply_to(2, OWNER, "превет")),
                     context) is True
    assert context.bot.edited == [] and "не исправлено" in context.bot.texts(OWNER_ID)[0]


async def test_marker_fixes_same_message_and_removes_marker(pool, fake_llm):
    context = make_context(pool)
    await seed_dialog(context)
    assert await run(owner_command("Превет, как дела !!"), context) is True

    bot = context.bot
    assert fake_llm["fix"] == ["Превет, как дела"]
    assert bot.edited[0]["message_id"] == 50 and bot.edited[0]["text"] == "Привет, как дела"
    assert bot.deleted == [] and bot.sent == []
    assert (await repo.get_message(pool, PEER_ID, 50))["text"] == "Привет, как дела"


async def test_marker_when_llm_is_down_only_removes_marker(pool, monkeypatch):
    async def broken(text):
        raise llm.LLMError("сервис правки недоступен (Timeout)")

    monkeypatch.setattr(llm, "fix_text", broken)
    context = make_context(pool)
    assert await run(owner_command("превет !!"), context) is True
    assert context.bot.edited[0]["text"] == "превет"
    assert "только убрал метку" in context.bot.texts(OWNER_ID)[0]


async def test_marker_keeps_formatting(pool, fake_llm):
    context = make_context(pool)
    entities = [{"type": "bold", "offset": 0, "length": 6}]
    assert await run(owner_command("превет всем !!", entities=entities), context) is True

    edit = context.bot.edited[0]
    assert edit["text"] == "превет всем" and fake_llm["fix"] == []
    assert [(e.type, e.offset, e.length) for e in edit["entities"]] == [("bold", 0, 6)]


async def test_marker_with_closed_window_stays(pool, fake_llm):
    context = make_context(pool)
    await archive.archive_message_handler(
        business_update(message_dict(1, PEER, text="давно", date=now_ts() - 30 * 3600)), context)
    assert await run(owner_command("превет !!"), context) is True
    assert context.bot.edited == [] and fake_llm["fix"] == []
    assert "метка !! осталась" in context.bot.texts(OWNER_ID)[0]


async def test_internal_error_is_reported_not_raised(pool, monkeypatch):
    async def boom(*args, **kwargs):
        raise RuntimeError("упало")

    monkeypatch.setattr(repo, "export_messages", boom)
    context = make_context(pool)
    assert await run(owner_command(".export"), context) is True
    assert "внутренняя ошибка" in context.bot.texts(OWNER_ID)[0]


# --- Порядок обработчиков в приложении ----------------------------------------------

async def test_application_stops_after_owner_command(pool, monkeypatch):
    app = main.build_application("123456:TEST-TOKEN")
    await owner.remember_connection(connection_update(
        rights={"can_reply": True, "can_delete_all_messages": True}).business_connection)
    app.bot_data[archive.DB_KEY] = ReadyDatabase(pool)
    app._initialized = True
    seen = []

    async def spy(update, context):
        seen.append(update.business_message.text)

    from telegram.ext import MessageHandler, filters
    app.add_handler(MessageHandler(filters.UpdateType.BUSINESS_MESSAGE, spy), group=99)
    bot = RecordingBot()
    monkeypatch.setattr(type(app), "bot", property(lambda self: bot))

    await app.process_update(owner_command(".help"))
    await app.process_update(business_update(message_dict(51, PEER, text=".help", date=now_ts())))
    await app.process_update(owner_command("просто текст", 52))

    assert seen == [".help", "просто текст"]  # команда владельца дальше не пошла; чужая — пошла
    assert bot.deleted == [[50]]
    assert (await repo.get_message(pool, PEER_ID, 50))["text"] == ".help"  # архив успел до команды
