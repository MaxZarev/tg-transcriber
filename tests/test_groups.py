"""Группы: в архив попадают только чаты, куда бота добавил владелец; из чужих бот выходит."""

from types import SimpleNamespace

from telegram import Update

import main
from db import repo
from handlers import archive, groups

from tests.conftest import OWNER, OWNER_ID, PEER, PEER_ID, T0, FakeBot
from tests.test_archive_handlers import ReadyDatabase

GROUP_ID = -1001234567890
GROUP_CHAT = {"id": GROUP_ID, "type": "supergroup", "title": "Рабочий чат"}
BOT_USER = {"id": 999, "is_bot": True, "first_name": "Бот", "username": "the_bot"}


# Поля, которые Telegram присылает у администратора (для остальных статусов лишние не мешают)
ADMIN_RIGHTS = {"is_anonymous": False, "can_be_edited": False, **{
    f"can_{name}": False for name in (
        "manage_chat", "delete_messages", "manage_video_chats", "restrict_members",
        "promote_members", "change_info", "invite_users", "post_stories", "edit_stories",
        "delete_stories", "manage_direct_messages", "manage_tags",
    )}}


class GroupBot(FakeBot):
    def __init__(self) -> None:
        super().__init__()
        self.left: list[int] = []

    async def leave_chat(self, chat_id: int) -> bool:
        self.left.append(chat_id)
        return True


def make_context(pool=None):
    bot_data = {archive.DB_KEY: ReadyDatabase(pool)} if pool is not None else {}
    return SimpleNamespace(bot=GroupBot(), bot_data=bot_data)


def group_update(message_id: int, sender: dict = PEER, *, edited: bool = False,
                 chat: dict = GROUP_CHAT, date: int = T0, **fields) -> Update:
    message = {"message_id": message_id, "date": date, "chat": chat, "from": sender, **fields}
    return Update.de_json({"update_id": 1, "edited_message" if edited else "message": message}, None)


def member_update(actor: dict, old: str, new: str, chat: dict = GROUP_CHAT) -> Update:
    return Update.de_json(
        {"update_id": 1, "my_chat_member": {
            "chat": chat, "from": actor, "date": T0,
            "old_chat_member": {"status": old, "user": BOT_USER, **ADMIN_RIGHTS},
            "new_chat_member": {"status": new, "user": BOT_USER, **ADMIN_RIGHTS},
        }},
        None,
    )


async def add_by_owner(context, monkeypatch) -> None:
    monkeypatch.setenv("OWNER_USER_IDS", str(OWNER_ID))
    await groups.membership_handler(member_update(OWNER, "left", "member"), context)


async def test_group_added_by_owner_is_archived(pool, monkeypatch):
    context = make_context(pool)
    await add_by_owner(context, monkeypatch)
    await groups.group_message_handler(group_update(1, text="Коллеги, привет"), context)
    await groups.group_message_handler(group_update(2, OWNER, text="Привет", date=T0 + 5), context)

    assert context.bot.left == []
    chat = await repo.get_chat(pool, GROUP_ID)
    assert (chat["type"], chat["title"]) == ("supergroup", "Рабочий чат")
    assert chat["settings"] == {"archive": True, "added_by": OWNER_ID}

    first, second = await repo.get_messages(pool, GROUP_ID)
    assert (first["text"], first["from_user_id"], first["is_outgoing"]) == (
        "Коллеги, привет", PEER_ID, False)
    assert (second["text"], second["from_user_id"], second["is_outgoing"]) == (
        "Привет", OWNER_ID, True)
    assert first["business_connection_id"] is None and first["source"] == "bot"


async def test_approval_survives_restart(pool, monkeypatch):
    context = make_context(pool)
    await add_by_owner(context, monkeypatch)
    groups.clear_cache()  # как после перезапуска: память пуста, разрешение берётся из базы
    await groups.group_message_handler(group_update(1, text="после перезапуска"), context)
    assert len(await repo.get_messages(pool, GROUP_ID)) == 1


async def test_bot_leaves_group_added_by_stranger(pool, monkeypatch):
    monkeypatch.setenv("OWNER_USER_IDS", str(OWNER_ID))
    context = make_context(pool)
    await groups.membership_handler(member_update(PEER, "left", "member"), context)
    await groups.group_message_handler(group_update(1, text="чужой чат"), context)

    assert context.bot.left == [GROUP_ID]
    assert await repo.get_chat(pool, GROUP_ID) is None
    assert await pool.fetchval("SELECT count(*) FROM messages") == 0


async def test_without_owner_list_nobody_is_owner(pool):
    context = make_context(pool)
    await groups.membership_handler(member_update(OWNER, "left", "member"), context)
    assert context.bot.left == [GROUP_ID]


async def test_unknown_group_is_not_archived(pool, monkeypatch):
    """Бот оказался в группе без отметки (например, добавили, пока он был выключен)."""
    monkeypatch.setenv("OWNER_USER_IDS", str(OWNER_ID))
    context = make_context(pool)
    await groups.group_message_handler(group_update(1, OWNER, text="даже от владельца"), context)
    assert await pool.fetchval("SELECT count(*) FROM messages") == 0


async def test_group_from_env_list_is_archived(pool, monkeypatch):
    monkeypatch.setenv("ARCHIVE_GROUP_IDS", f"{GROUP_ID}, -5")
    context = make_context(pool)
    await groups.membership_handler(member_update(PEER, "left", "member"), context)
    await groups.group_message_handler(group_update(1, text="из списка"), context)
    assert context.bot.left == []
    assert len(await repo.get_messages(pool, GROUP_ID)) == 1


async def test_removal_stops_archive_but_keeps_messages(pool, monkeypatch):
    context = make_context(pool)
    await add_by_owner(context, monkeypatch)
    await groups.group_message_handler(group_update(1, text="до"), context)
    await groups.membership_handler(member_update(PEER, "member", "left"), context)
    await groups.group_message_handler(group_update(2, text="после"), context)

    assert [m["text"] for m in await repo.get_messages(pool, GROUP_ID)] == ["до"]
    assert (await repo.get_chat(pool, GROUP_ID))["settings"]["archive"] is False


async def test_promotion_by_someone_else_changes_nothing(pool, monkeypatch):
    context = make_context(pool)
    await add_by_owner(context, monkeypatch)
    await groups.membership_handler(member_update(PEER, "member", "administrator"), context)
    await groups.group_message_handler(group_update(1, text="всё ещё пишем"), context)
    assert context.bot.left == []
    assert len(await repo.get_messages(pool, GROUP_ID)) == 1


async def test_edit_and_document_in_group(pool, monkeypatch):
    context = make_context(pool)
    await add_by_owner(context, monkeypatch)
    await groups.group_message_handler(group_update(1, text="цена 100"), context)
    await groups.group_message_handler(
        group_update(1, edited=True, text="цена 120", edit_date=T0 + 60), context)
    await groups.group_message_handler(
        group_update(2, caption="договор", document={
            "file_id": "F1", "file_unique_id": "U1", "file_name": "dogovor.pdf"}), context)

    assert (await repo.get_message(pool, GROUP_ID, 1))["text"] == "цена 120"
    assert [v["text"] for v in await repo.get_message_versions(pool, GROUP_ID, 1)] == ["цена 100"]
    doc = await repo.get_message(pool, GROUP_ID, 2)
    assert (doc["media_type"], doc["file_id"], doc["caption"]) == ("document", "F1", "договор")
    assert doc["raw"]["document"]["file_name"] == "dogovor.pdf"


async def test_migration_to_supergroup_keeps_approval(pool, monkeypatch):
    old_chat = {"id": -555, "type": "group", "title": "Рабочий чат"}
    monkeypatch.setenv("OWNER_USER_IDS", str(OWNER_ID))
    context = make_context(pool)
    await groups.membership_handler(member_update(OWNER, "left", "member", old_chat), context)
    await groups.group_message_handler(
        group_update(1, chat=old_chat, migrate_to_chat_id=GROUP_ID), context)
    groups.clear_cache()
    await groups.group_message_handler(group_update(1, text="уже супергруппа"), context)
    assert len(await repo.get_messages(pool, GROUP_ID)) == 1


async def test_private_and_archive_off_are_ignored(monkeypatch):
    monkeypatch.setenv("OWNER_USER_IDS", str(OWNER_ID))
    context = make_context()  # архив выключен
    private = {"id": PEER_ID, "type": "private", "first_name": "Анна"}
    await groups.group_message_handler(group_update(1, chat=private, text="личное"), context)
    await groups.membership_handler(member_update(OWNER, "left", "member"), context)
    await groups.group_message_handler(group_update(1, text="без базы"), context)
    assert context.bot.left == []


def test_application_listens_to_groups_and_keeps_commands_private():
    app = main.build_application("123:TEST")
    assert {"message", "edited_message", "my_chat_member"} <= set(main.ALLOWED_UPDATES)
    callbacks = [h.callback for h in app.handlers[archive.ARCHIVE_GROUP]]
    assert groups.group_message_handler in callbacks and groups.membership_handler in callbacks

    start = next(h for h in app.handlers[0] if getattr(h, 'commands', None) and 'start' in h.commands)
    in_group = group_update(1, text="/start", entities=[{"type": "bot_command", "offset": 0, "length": 6}])
    assert not start.filters.check_update(in_group)
    assert not app.handlers[archive.ARCHIVE_GROUP][0].check_update(in_group)  # не бизнес-сообщение


async def test_group_voice_is_transcribed_into_archive_silently(pool, monkeypatch):
    context = make_context(pool)
    await add_by_owner(context, monkeypatch)

    class FakeFile:
        async def download_as_bytearray(self):
            return bytearray(b"ogg")

    sent = []

    async def get_file(file_id):
        return FakeFile()

    async def fake_transcribe(data):
        return "Текст голосового."

    context.bot.get_file = get_file
    context.bot.send_message = lambda *a, **k: sent.append(1)
    monkeypatch.setattr(groups, "transcribe", fake_transcribe)
    tasks = []
    context.application = SimpleNamespace(create_task=lambda coro, update=None: tasks.append(coro))

    voice = {"file_id": "f1", "file_unique_id": "u1", "duration": 5, "file_size": 1000}
    await groups.group_message_handler(group_update(7, voice=voice), context)
    assert len(tasks) == 1
    await tasks[0]

    row = await repo.get_message(pool, GROUP_ID, 7)
    assert row["transcript"] == "Текст голосового."
    assert sent == []  # в группу бот ничего не отправил


async def _send_group_voice(pool, monkeypatch, sender, *, reply_enabled):
    context = make_context(pool)
    await add_by_owner(context, monkeypatch)
    if reply_enabled:
        await repo.set_owner_setting(pool, OWNER_ID, groups.GROUP_VOICE_REPLY_SETTING, True)

    class FakeFile:
        async def download_as_bytearray(self):
            return bytearray(b"ogg")

    sent = []

    async def get_file(file_id):
        return FakeFile()

    async def send_message(chat_id, text, **kwargs):
        sent.append((chat_id, text, kwargs["reply_parameters"].message_id))

    async def fake_transcribe(data):
        return "Текст голосового."

    context.bot.get_file = get_file
    context.bot.send_message = send_message
    monkeypatch.setattr(groups, "transcribe", fake_transcribe)
    tasks = []
    context.application = SimpleNamespace(create_task=lambda coro, update=None: tasks.append(coro))
    voice = {"file_id": "f1", "file_unique_id": "u1", "duration": 5, "file_size": 1000}
    await groups.group_message_handler(group_update(8, sender, voice=voice), context)
    await tasks[0]
    assert (await repo.get_message(pool, GROUP_ID, 8))["transcript"] == "Текст голосового."
    return sent


async def test_owner_group_voice_gets_reply_when_enabled(pool, monkeypatch):
    sent = await _send_group_voice(pool, monkeypatch, OWNER, reply_enabled=True)
    assert sent == [(GROUP_ID, "Текст голосового.", 8)]


async def test_owner_group_voice_stays_silent_by_default(pool, monkeypatch):
    assert await _send_group_voice(pool, monkeypatch, OWNER, reply_enabled=False) == []


async def test_peer_group_voice_never_gets_reply(pool, monkeypatch):
    assert await _send_group_voice(pool, monkeypatch, PEER, reply_enabled=True) == []


def test_parse_group_command():
    parse = groups.parse_group_command
    assert parse("/gvoice on", "the_bot") == ("gvoice", "on")
    assert parse("/gvoice@The_Bot off", "the_bot") == ("gvoice", "off")
    assert parse("/text", "the_bot") == ("text", "")
    assert parse("/text me", "the_bot") == ("text", "me")
    assert parse("/gvoice@other_bot on", "the_bot") is None
    assert parse("привет /gvoice on", "the_bot") is None
    assert parse("/start", "the_bot") is None


async def _group_command(pool, monkeypatch, sender, text="/gvoice on"):
    context = make_context(pool)
    await add_by_owner(context, monkeypatch)
    sent, deleted = [], []

    async def send_message(chat_id, text, **kwargs):
        sent.append(chat_id)

    async def delete_message(chat_id, message_id):
        deleted.append(message_id)

    context.bot.send_message = send_message
    context.bot.delete_message = delete_message
    context.bot.username = "the_bot"
    await groups.group_message_handler(group_update(9, sender, text=text), context)
    chat = await repo.get_chat(pool, GROUP_ID)
    return chat["settings"].get(groups.GROUP_VOICE_REPLY_SETTING), sent, deleted


async def test_owner_command_in_group_sets_group_setting(pool, monkeypatch):
    value, sent, deleted = await _group_command(pool, monkeypatch, OWNER)
    assert value is True
    assert sent == [OWNER_ID]  # подтверждение — в личный чат, не в группу
    assert deleted == [9]


async def test_peer_command_in_group_is_plain_text(pool, monkeypatch):
    value, sent, deleted = await _group_command(pool, monkeypatch, PEER)
    assert value is None and sent == [] and deleted == []


async def test_group_setting_overrides_global(pool, monkeypatch):
    await _group_command(pool, monkeypatch, OWNER, "/gvoice off")
    assert await _send_group_voice(pool, monkeypatch, OWNER, reply_enabled=True) == []


PEER_VOICE = {"message_id": 30, "date": T0, "chat": GROUP_CHAT, "from": PEER,
              "voice": {"file_id": "f9", "file_unique_id": "u9", "duration": 5, "file_size": 1000}}


async def _text_command(pool, monkeypatch, sender, text="/text", reply=PEER_VOICE):
    context = make_context(pool)
    await add_by_owner(context, monkeypatch)

    class FakeFile:
        async def download_as_bytearray(self):
            return bytearray(b"ogg")

    sent, calls = [], []

    async def get_file(file_id):
        return FakeFile()

    async def send_message(chat_id, text, **kwargs):
        params = kwargs.get("reply_parameters")
        sent.append((chat_id, text, params.message_id if params else None))

    async def delete_message(chat_id, message_id):
        pass

    async def fake_transcribe(data):
        calls.append(1)
        return "Чужое голосовое."

    context.bot.get_file = get_file
    context.bot.send_message = send_message
    context.bot.delete_message = delete_message
    context.bot.username = "the_bot"
    monkeypatch.setattr(groups, "transcribe", fake_transcribe)
    tasks = []
    context.application = SimpleNamespace(create_task=lambda coro, update=None: tasks.append(coro))
    fields = {"text": text}
    if reply:
        fields["reply_to_message"] = reply
    await groups.group_message_handler(group_update(31, sender, **fields), context)
    for task in tasks:
        await task
    return sent, calls


async def test_text_command_replies_under_peer_voice(pool, monkeypatch):
    sent, calls = await _text_command(pool, monkeypatch, OWNER)
    assert sent == [(GROUP_ID, "Чужое голосовое.", 30)]
    assert calls == [1]


async def test_text_me_goes_to_owner_private_chat(pool, monkeypatch):
    sent, _ = await _text_command(pool, monkeypatch, OWNER, "/text me")
    assert [(chat, reply_to) for chat, _, reply_to in sent] == [(OWNER_ID, None)]
    assert "Чужое голосовое." in sent[0][1]


async def test_text_command_from_peer_is_ignored(pool, monkeypatch):
    sent, calls = await _text_command(pool, monkeypatch, PEER)
    assert sent == [] and calls == []


async def test_text_command_without_voice_explains_privately(pool, monkeypatch):
    sent, calls = await _text_command(pool, monkeypatch, OWNER, reply=None)
    assert [chat for chat, _, _ in sent] == [OWNER_ID] and calls == []
    assert "до того, как бота добавили" in sent[0][1]
