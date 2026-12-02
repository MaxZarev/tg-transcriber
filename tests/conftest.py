"""Общие заготовки тестов.

Тестам с базой нужен Postgres: `scripts/test-db.sh up` (адрес попадает в .test-db-url)
или переменная TEST_DATABASE_URL. Если базы нет, такие тесты пропускаются.
"""

import os
from pathlib import Path

import asyncpg
import pytest
from telegram import Update

from db import create_pool
from db.migrate import apply_migrations
from handlers import groups
from services import owner

ROOT = Path(__file__).resolve().parent.parent

OWNER_ID = 1001       # владелец бизнес-аккаунта
PEER_ID = 2002        # собеседник (в личной переписке id чата = id собеседника)
CONNECTION_ID = "conn-1"
T0 = 1_780_000_000    # базовое время сообщений, unix


def _test_database_url() -> str | None:
    url = os.environ.get("TEST_DATABASE_URL")
    if url:
        return url
    url_file = ROOT / ".test-db-url"
    return url_file.read_text().strip() if url_file.exists() else None


@pytest.fixture
def database_url() -> str:
    url = _test_database_url()
    if not url:
        pytest.skip("тестовая база не поднята: запусти scripts/test-db.sh up")
    return url


@pytest.fixture
async def empty_pool(database_url):
    """Пул к чистой базе без таблиц."""
    try:
        pool = await create_pool(database_url, timeout=3)
    except (OSError, asyncpg.PostgresError, TimeoutError) as e:
        pytest.skip(f"тестовая база недоступна ({type(e).__name__}): запусти scripts/test-db.sh up")
    await pool.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    yield pool
    await pool.close()


@pytest.fixture
async def pool(empty_pool):
    """Пул к базе с применёнными миграциями."""
    await apply_migrations(empty_pool)
    return empty_pool


@pytest.fixture(autouse=True)
def _clean_owner_state(monkeypatch):
    monkeypatch.delenv("OWNER_USER_IDS", raising=False)
    monkeypatch.delenv("ARCHIVE_GROUP_IDS", raising=False)
    owner.clear_cache()
    groups.clear_cache()
    yield
    owner.clear_cache()
    groups.clear_cache()


# --- Заготовки обновлений Telegram в формате Bot API ---------------------------

def user_dict(user_id: int, first_name: str = "Имя", **extra) -> dict:
    return {"id": user_id, "is_bot": False, "first_name": first_name, **extra}


OWNER = user_dict(OWNER_ID, "Иван", username="owner")
PEER = user_dict(PEER_ID, "Анна", last_name="Петрова", username="anna")
PEER_CHAT = {"id": PEER_ID, "type": "private", "first_name": "Анна", "last_name": "Петрова",
             "username": "anna"}


def message_dict(message_id: int, sender: dict = PEER, *, date: int = T0, **fields) -> dict:
    return {
        "message_id": message_id,
        "date": date,
        "chat": PEER_CHAT,
        "from": sender,
        "business_connection_id": CONNECTION_ID,
        **fields,
    }


def business_update(message: dict, *, edited: bool = False, update_id: int = 1) -> Update:
    key = "edited_business_message" if edited else "business_message"
    return Update.de_json({"update_id": update_id, key: message}, None)


def deleted_update(message_ids: list[int], update_id: int = 1) -> Update:
    return Update.de_json(
        {"update_id": update_id, "deleted_business_messages": {
            "business_connection_id": CONNECTION_ID, "chat": PEER_CHAT, "message_ids": message_ids,
        }},
        None,
    )


def connection_dict(connection_id: str = CONNECTION_ID, user: dict = OWNER, *,
                    is_enabled: bool = True, rights: dict | None = None) -> dict:
    data = {"id": connection_id, "user": user, "user_chat_id": user["id"], "date": T0,
            "is_enabled": is_enabled}
    if rights is not None:
        data["rights"] = rights
    return data


def connection_update(**kwargs) -> Update:
    return Update.de_json({"update_id": 1, "business_connection": connection_dict(**kwargs)}, None)


class FakeBot:
    """Вместо Telegram: отдаёт бизнес-подключения из словаря и считает обращения."""

    def __init__(self, connections: dict[str, dict] | None = None) -> None:
        self.connections = connections or {}
        self.calls = 0

    async def get_business_connection(self, business_connection_id: str):
        from telegram import BusinessConnection
        from telegram.error import BadRequest

        self.calls += 1
        if business_connection_id not in self.connections:
            raise BadRequest("Business connection not found")
        return BusinessConnection.de_json(self.connections[business_connection_id], None)


class RecordingBot(FakeBot):
    """Вместо Telegram для команд: запоминает вызовы, отправленное возвращает как Message.

    fail — имена методов, которые должны упасть с BadRequest (как отказ Telegram).
    """

    DEFAULT_RIGHTS = {"can_reply": True, "can_delete_all_messages": True}
    username = "test_bot"

    def __init__(self, rights: dict | None = None, fail: tuple[str, ...] = ()) -> None:
        rights = self.DEFAULT_RIGHTS if rights is None else rights
        super().__init__({CONNECTION_ID: connection_dict(rights=rights)})
        self.fail = set(fail)
        self.sent: list[dict] = []        # send_message
        self.documents: list[dict] = []   # send_document
        self.edited: list[dict] = []      # edit_message_text / edit_message_caption
        self.deleted: list[list[int]] = []
        self._next_id = 500

    def _check(self, method: str) -> None:
        from telegram.error import BadRequest

        if method in self.fail:
            raise BadRequest("Business peer usage missing")

    def texts(self, chat_id: int) -> list[str]:
        """Тексты, отправленные в чат (для чата бота chat_id = OWNER_ID)."""
        return [m["text"] for m in self.sent if m["chat_id"] == chat_id]

    def _message(self, chat_id: int, message_id: int, business_connection_id, **fields):
        import time

        from telegram import Message

        chat = PEER_CHAT if chat_id == PEER_ID else {"id": chat_id, "type": "private"}
        data = {"message_id": message_id, "date": int(time.time()), "chat": chat, **fields}
        if business_connection_id:
            data.update({"from": OWNER, "business_connection_id": business_connection_id,
                         "sender_business_bot": {"id": 999, "is_bot": True, "first_name": "Бот"}})
        return Message.de_json(data, None)

    async def send_message(self, **kwargs):
        self._check("send_message")
        self.sent.append(kwargs)
        self._next_id += 1
        return self._message(kwargs["chat_id"], self._next_id,
                             kwargs.get("business_connection_id"), text=kwargs["text"])

    async def send_document(self, **kwargs):
        self._check("send_document")
        self.documents.append(kwargs)

    async def edit_message_text(self, **kwargs):
        self._check("edit_message_text")
        self.edited.append(kwargs)
        return self._message(kwargs["chat_id"], kwargs["message_id"],
                             kwargs.get("business_connection_id"), text=kwargs["text"],
                             edit_date=T0 + 999)

    async def edit_message_caption(self, **kwargs):
        self._check("edit_message_caption")
        self.edited.append(kwargs)
        return self._message(kwargs["chat_id"], kwargs["message_id"],
                             kwargs.get("business_connection_id"), caption=kwargs["caption"])

    async def delete_business_messages(self, business_connection_id, message_ids):
        self._check("delete_business_messages")
        self.deleted.append(list(message_ids))
        return True

    async def get_file(self, file_id):
        from types import SimpleNamespace

        async def download_as_bytearray():
            return bytearray(b"ogg")
        return SimpleNamespace(download_as_bytearray=download_as_bytearray)


class ReadyDatabase:
    """Database с уже готовым пулом."""

    def __init__(self, pool) -> None:
        self._pool = pool

    async def pool(self):
        return self._pool


def make_context(pool=None, bot=None):
    """Контекст обработчика: бот-заглушка и база (или без базы — архив выключен)."""
    from types import SimpleNamespace

    bot = bot or RecordingBot()
    return SimpleNamespace(bot=bot, bot_data={"db": ReadyDatabase(pool)} if pool is not None else {})


def bot_chat_update(text: str, sender: dict = OWNER, *, chat_type: str = "private",
                    bot=None) -> Update:
    """Сообщение в личном чате с ботом (или в группе, если chat_type другой).

    bot нужен только при прогоне через Application: CommandHandler сверяет имя бота.
    """
    import time

    chat = {"id": sender["id"], "type": "private", "first_name": sender["first_name"]}
    if chat_type != "private":
        chat = {"id": -100500, "type": chat_type, "title": "Группа"}
    message = {"message_id": 1, "date": int(time.time()), "chat": chat, "from": sender, "text": text}
    if text.startswith("/"):
        message["entities"] = [{"type": "bot_command", "offset": 0,
                                "length": len(text.split()[0])}]
    return Update.de_json({"update_id": 1, "message": message}, bot)
