"""Обработчики архива: обновления Telegram доходят до базы и не мешают остальному боту."""

from types import SimpleNamespace

import main
from db import Database, repo
from handlers import archive
from services import owner

from tests.conftest import (
    CONNECTION_ID, OWNER, OWNER_ID, PEER_ID, T0, FakeBot, business_update, connection_dict,
    connection_update, deleted_update, message_dict,
)


class ReadyDatabase:
    """Database с уже готовым пулом."""

    def __init__(self, pool) -> None:
        self._pool = pool

    async def pool(self):
        return self._pool


def make_context(pool=None, bot=None):
    bot = bot or FakeBot({CONNECTION_ID: connection_dict(rights={"can_reply": True})})
    bot_data = {archive.DB_KEY: ReadyDatabase(pool)} if pool is not None else {}
    return SimpleNamespace(bot=bot, bot_data=bot_data)


async def test_incoming_and_outgoing_messages_are_saved(pool):
    context = make_context(pool)
    await archive.archive_message_handler(
        business_update(message_dict(1, text="Здравствуйте")), context)
    await archive.archive_message_handler(
        business_update(message_dict(2, OWNER, text="Добрый день", date=T0 + 30)), context)

    incoming, outgoing = await repo.get_messages(pool, PEER_ID)
    assert (incoming["text"], incoming["is_outgoing"], incoming["from_user_id"]) == (
        "Здравствуйте", False, PEER_ID)
    assert (outgoing["text"], outgoing["is_outgoing"], outgoing["from_user_id"]) == (
        "Добрый день", True, OWNER_ID)
    assert incoming["business_connection_id"] == CONNECTION_ID
    assert incoming["raw"]["text"] == "Здравствуйте"

    chat = await repo.get_chat(pool, PEER_ID)
    assert chat["business_connection_id"] == CONNECTION_ID
    assert chat["last_incoming_at"] == incoming["date"]  # моё сообщение окно не сдвигает
    assert await pool.fetchval("SELECT count(*) FROM users") == 2
    assert (await repo.get_business_connection(pool, CONNECTION_ID))["user_id"] == OWNER_ID
    assert context.bot.calls == 1


async def test_edit_goes_to_versions(pool):
    context = make_context(pool)
    await archive.archive_message_handler(business_update(message_dict(1, text="Превет")), context)
    await archive.archive_message_handler(
        business_update(message_dict(1, text="Привет", edit_date=T0 + 60), edited=True), context)

    assert (await repo.get_message(pool, PEER_ID, 1))["text"] == "Привет"
    versions = await repo.get_message_versions(pool, PEER_ID, 1)
    assert [v["text"] for v in versions] == ["Превет"]


async def test_delete_marks_but_keeps_text(pool):
    context = make_context(pool)
    await archive.archive_message_handler(business_update(message_dict(1, text="лишнее")), context)
    await archive.archive_deleted_handler(deleted_update([1, 2]), context)

    row = await repo.get_message(pool, PEER_ID, 1)
    assert row["deleted_at"] is not None and row["text"] == "лишнее"


async def test_connection_update_saves_rights_and_owner(pool):
    context = make_context(pool, FakeBot())
    await archive.archive_connection_handler(
        connection_update(rights={"can_reply": True, "can_delete_all_messages": True}), context)

    saved = await repo.get_business_connection(pool, CONNECTION_ID)
    assert saved["user_id"] == OWNER_ID and saved["can_reply"] is True
    assert saved["rights"]["can_delete_all_messages"] is True

    await archive.archive_connection_handler(connection_update(is_enabled=False), context)
    saved = await repo.get_business_connection(pool, CONNECTION_ID)
    assert saved["is_enabled"] is False and saved["can_reply"] is False
    assert await owner.get_owner_id(context.bot, CONNECTION_ID) == OWNER_ID
    assert context.bot.calls == 0


async def test_message_is_saved_even_if_telegram_hides_connection(pool):
    context = make_context(pool, FakeBot())  # get_business_connection падает
    await archive.archive_message_handler(business_update(message_dict(1, text="входящее")), context)
    await archive.archive_message_handler(
        business_update(message_dict(2, OWNER, text="моё")), context)

    rows = await repo.get_messages(pool, PEER_ID)
    assert [r["is_outgoing"] for r in rows] == [False, True]


async def test_whitelist_skips_foreign_connections(pool, monkeypatch):
    monkeypatch.setenv("OWNER_USER_IDS", "555")
    await archive.archive_message_handler(
        business_update(message_dict(1, text="чужая переписка")), make_context(pool))
    assert await pool.fetchval("SELECT count(*) FROM messages") == 0


async def test_voice_transcript_is_written_to_its_message(pool):
    context = make_context(pool)
    voice = {"file_id": "v", "file_unique_id": "vu", "duration": 5}
    await archive.archive_message_handler(business_update(message_dict(7, voice=voice)), context)

    await archive.save_transcript(context, PEER_ID, 7, "Перезвони мне вечером")
    await archive.save_transcript(context, PEER_ID, 404, "нет такого сообщения")  # только лог

    row = await repo.get_message(pool, PEER_ID, 7)
    assert (row["media_type"], row["duration"], row["transcript"]) == (
        "voice", 5, "Перезвони мне вечером")
    assert [m["message_id"] for m in await repo.search_messages(pool, "перезвонить")] == [7]


async def test_archive_off_handlers_do_nothing():
    context = make_context(pool=None)
    await archive.archive_message_handler(business_update(message_dict(1, text="x")), context)
    await archive.archive_deleted_handler(deleted_update([1]), context)
    await archive.archive_connection_handler(connection_update(), context)
    await archive.save_transcript(context, PEER_ID, 1, "текст")
    assert context.bot.calls == 0
    assert await owner.get_owner_id(context.bot, CONNECTION_ID) == OWNER_ID  # владелец запомнен


async def test_unreachable_database_does_not_break_handlers(caplog):
    database = Database("postgresql://nobody:nopass@127.0.0.1:1/none")  # порт закрыт
    assert await database.connect() is False
    assert await database.pool() is None  # повторная попытка отложена, без исключений
    assert "база недоступна" in caplog.text
    assert "nopass" not in caplog.text

    context = SimpleNamespace(bot=FakeBot(), bot_data={archive.DB_KEY: database})
    await archive.archive_message_handler(business_update(message_dict(1, text="x")), context)
    await archive.archive_deleted_handler(deleted_update([1]), context)
    await archive.save_transcript(context, PEER_ID, 1, "текст")
    await database.close()


async def test_database_connects_migrates_and_closes(database_url, empty_pool):
    database = Database(database_url)
    assert await database.connect() is True
    pool = await database.pool()
    assert await pool.fetchval("SELECT count(*) FROM schema_migrations") >= 1
    await database.close()
    assert database._pool is None


async def test_broken_database_error_is_logged_not_raised(pool, caplog):
    await pool.execute("DROP TABLE messages CASCADE")
    context = make_context(pool)
    await archive.archive_message_handler(business_update(message_dict(1, text="x")), context)
    assert "не удалось сохранить сообщение" in caplog.text


async def test_application_runs_archive_before_other_handlers(pool):
    app = main.build_application("123456:TEST-TOKEN")
    assert list(app.handlers) == [archive.ARCHIVE_GROUP, 0, 1]
    assert {"business_connection", "business_message", "edited_business_message",
            "deleted_business_messages", "message"} <= set(main.ALLOWED_UPDATES)

    # владелец известен заранее, чтобы тест не ходил в Telegram
    await owner.remember_connection(connection_update().business_connection)
    app.bot_data[archive.DB_KEY] = ReadyDatabase(pool)
    app._initialized = True  # настоящий initialize() идёт в Telegram за getMe
    await app.process_update(business_update(message_dict(1, text="через приложение")))

    assert (await repo.get_message(pool, PEER_ID, 1))["text"] == "через приложение"


async def test_post_init_without_database_url_only_warns(monkeypatch, caplog):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    app = SimpleNamespace(bot_data={})
    await main.post_init(app)
    await main.post_shutdown(app)
    assert app.bot_data == {}
    assert "архив выключен" in caplog.text


class VoiceBot(FakeBot):
    """Запоминает, что бот отправил и исправил в чате."""

    def __init__(self) -> None:
        super().__init__({CONNECTION_ID: connection_dict(rights={"can_reply": True})})
        self.sent: list[dict] = []
        self.edited: list[dict] = []

    async def send_message(self, **kwargs):
        self.sent.append(kwargs)
        return SimpleNamespace(message_id=100 + len(self.sent))

    async def edit_message_text(self, **kwargs):
        self.edited.append(kwargs)

    async def get_file(self, file_id):
        async def download_as_bytearray():
            return bytearray(b"ogg")
        return SimpleNamespace(download_as_bytearray=download_as_bytearray)


async def test_voice_reply_is_unchanged_and_transcript_is_archived(pool, monkeypatch):
    from handlers import voice

    async def fake_transcribe(audio_bytes: bytes) -> str:
        return "перезвони мне вечером"

    async def fake_clean(text: str) -> str:
        return "Перезвони мне вечером."

    monkeypatch.setattr(voice, "transcribe", fake_transcribe)
    monkeypatch.setattr(voice, "clean_text", fake_clean)
    context = make_context(pool, VoiceBot())
    update = business_update(message_dict(
        7, voice={"file_id": "v", "file_unique_id": "vu", "duration": 5}))

    await archive.archive_message_handler(update, context)  # группа -1 срабатывает первой
    await voice.business_voice_handler(update, context)

    assert len(context.bot.sent) == 1 and context.bot.sent[0]["reply_to_message_id"] == 7
    assert context.bot.edited[-1]["text"] == "anna надиктовал:\n\n<i>Перезвони мне вечером.</i>"
    assert (await repo.get_message(pool, PEER_ID, 7))["transcript"] == "Перезвони мне вечером."


async def test_voice_works_with_archive_off(monkeypatch):
    from handlers import voice

    async def fake_transcribe(audio_bytes: bytes) -> str:
        return "текст"

    async def fake_clean(text: str) -> str:
        return "Текст."

    monkeypatch.setattr(voice, "transcribe", fake_transcribe)
    monkeypatch.setattr(voice, "clean_text", fake_clean)
    context = make_context(pool=None, bot=VoiceBot())

    await voice.business_voice_handler(business_update(message_dict(
        7, voice={"file_id": "v", "file_unique_id": "vu", "duration": 5})), context)

    assert context.bot.edited[-1]["text"] == "anna надиктовал:\n\n<i>Текст.</i>"


def test_is_bot_chat():
    from types import SimpleNamespace as NS
    from handlers.archive import is_bot_chat

    human = NS(chat=NS(type="private", id=1, username="anna"), from_user=NS(is_bot=False, id=1))
    bot_in = NS(chat=NS(type="private", id=2, username=None), from_user=NS(is_bot=True, id=2))
    bot_out = NS(chat=NS(type="private", id=2, username="Some_Bot"), from_user=NS(is_bot=False, id=9))
    assert not is_bot_chat(human)
    assert is_bot_chat(bot_in)
    assert is_bot_chat(bot_out)
