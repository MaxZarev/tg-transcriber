"""Модуль доступа к данным: сохранение, дедупликация, правки, удаление, выборки, поиск."""

from datetime import datetime, timedelta, timezone

from db import repo

from tests.conftest import CONNECTION_ID, OWNER_ID, PEER_ID, T0

BASE = datetime.fromtimestamp(T0, tz=timezone.utc)
CHAT = {"id": PEER_ID, "type": "private", "first_name": "Анна", "last_name": "Петрова",
        "username": "anna", "business_connection_id": CONNECTION_ID}
OTHER_CHAT = {"id": 3003, "type": "private", "first_name": "Борис"}


def msg(message_id: int, text: str | None = None, *, minutes: int = 0, chat_id: int = PEER_ID,
        **fields) -> dict:
    return {
        "chat_id": chat_id, "message_id": message_id, "from_user_id": chat_id,
        "is_outgoing": False, "date": BASE + timedelta(minutes=minutes), "text": text,
        "source": "bot", "raw": {"message_id": message_id, "from": "bot-api"}, **fields,
    }


async def test_save_message_creates_chat_user_and_row(pool):
    sender = {"id": PEER_ID, "is_bot": False, "first_name": "Анна", "username": "anna"}
    row_id = await repo.save_message(pool, msg(1, "Привет"), chat=CHAT, sender=sender)

    saved = await repo.get_message(pool, PEER_ID, 1)
    assert saved["id"] == row_id
    assert saved["text"] == "Привет"
    assert saved["raw"] == {"message_id": 1, "from": "bot-api"}
    assert saved["deleted_at"] is None
    chat = await repo.get_chat(pool, PEER_ID)
    assert chat["first_name"] == "Анна" and chat["settings"] == {}
    assert chat["last_incoming_at"] == BASE
    assert await pool.fetchval("SELECT username FROM users WHERE id = $1", PEER_ID) == "anna"


async def test_same_message_twice_is_one_row_without_versions(pool):
    first = await repo.save_message(pool, msg(1, "Привет"), chat=CHAT)
    second = await repo.save_message(pool, msg(1, "Привет"), chat=CHAT)

    assert first == second
    assert await pool.fetchval("SELECT count(*) FROM messages") == 1
    assert await repo.get_message_versions(pool, PEER_ID, 1) == []


async def test_userbot_import_lands_in_bot_row(pool):
    await repo.save_message(pool, msg(1, media_type="voice", file_id="bot-file", duration=7),
                            chat=CHAT)
    await repo.set_transcript(pool, PEER_ID, 1, "расшифровка от бота")

    await repo.save_message(pool, {
        "chat_id": PEER_ID, "message_id": 1, "from_user_id": PEER_ID, "is_outgoing": False,
        "date": BASE, "media_type": "voice", "source": "userbot", "raw": {"from": "telethon"},
    })

    assert await pool.fetchval("SELECT count(*) FROM messages") == 1
    row = await repo.get_message(pool, PEER_ID, 1)
    assert row["source"] == "bot"
    assert row["raw"] == {"message_id": 1, "from": "bot-api"}
    assert row["file_id"] == "bot-file" and row["duration"] == 7
    assert row["transcript"] == "расшифровка от бота"


async def test_bot_message_upgrades_userbot_row(pool):
    await repo.save_message(pool, {
        "chat_id": PEER_ID, "message_id": 5, "date": BASE, "text": "история",
        "source": "userbot", "raw": {"from": "telethon"},
    }, chat=CHAT)
    await repo.save_message(pool, msg(5, "история", business_connection_id=CONNECTION_ID))

    row = await repo.get_message(pool, PEER_ID, 5)
    assert row["source"] == "bot"
    assert row["raw"]["from"] == "bot-api"
    assert row["business_connection_id"] == CONNECTION_ID
    assert await pool.fetchval("SELECT count(*) FROM messages") == 1


async def test_edit_keeps_old_text_as_version(pool):
    await repo.save_message(pool, msg(1, "Превет"), chat=CHAT)
    await repo.save_message(pool, msg(1, "Привет", edit_date=BASE + timedelta(minutes=1)))
    await repo.save_message(pool, msg(1, "Привет!", edit_date=BASE + timedelta(minutes=2)))

    row = await repo.get_message(pool, PEER_ID, 1)
    assert row["text"] == "Привет!"
    assert row["edit_date"] == BASE + timedelta(minutes=2)
    versions = await repo.get_message_versions(pool, PEER_ID, 1)
    assert [v["text"] for v in versions] == ["Превет", "Привет"]
    assert [v["edit_date"] for v in versions] == [BASE, BASE + timedelta(minutes=1)]
    assert all(v["recorded_at"] is not None for v in versions)


async def test_caption_edit_is_versioned_too(pool):
    await repo.save_message(pool, msg(2, caption="старая подпись", media_type="photo"), chat=CHAT)
    await repo.save_message(pool, msg(2, caption="новая подпись", media_type="photo"))

    versions = await repo.get_message_versions(pool, PEER_ID, 2)
    assert [v["caption"] for v in versions] == ["старая подпись"]


async def test_mark_deleted_keeps_text(pool):
    await repo.save_message(pool, msg(1, "секрет"), chat=CHAT)
    await repo.save_message(pool, msg(2, "остаётся"))

    assert await repo.mark_deleted(pool, PEER_ID, [1, 999]) == 1
    deleted = await repo.get_message(pool, PEER_ID, 1)
    assert deleted["deleted_at"] is not None and deleted["text"] == "секрет"
    assert (await repo.get_message(pool, PEER_ID, 2))["deleted_at"] is None

    first_mark = deleted["deleted_at"]
    assert await repo.mark_deleted(pool, PEER_ID, [1]) == 0  # повтор не сдвигает отметку
    assert (await repo.get_message(pool, PEER_ID, 1))["deleted_at"] == first_mark


async def test_resaving_deleted_message_keeps_deleted_mark(pool):
    await repo.save_message(pool, msg(1, "текст"), chat=CHAT)
    await repo.mark_deleted(pool, PEER_ID, [1])
    await repo.save_message(pool, msg(1, "текст", source="userbot"))
    assert (await repo.get_message(pool, PEER_ID, 1))["deleted_at"] is not None


async def test_set_transcript(pool):
    await repo.save_message(pool, msg(1, media_type="voice", file_id="f"), chat=CHAT)

    assert await repo.set_transcript(pool, PEER_ID, 1, "Добрый день") is True
    assert (await repo.get_message(pool, PEER_ID, 1))["transcript"] == "Добрый день"
    assert await repo.set_transcript(pool, PEER_ID, 404, "нет такого") is False


async def test_last_incoming_moves_only_on_incoming(pool):
    await repo.save_message(pool, msg(1, "входящее", minutes=0), chat=CHAT)
    await repo.save_message(pool, msg(2, "моё", minutes=10, is_outgoing=True,
                                      from_user_id=OWNER_ID))
    assert (await repo.get_chat(pool, PEER_ID))["last_incoming_at"] == BASE

    await repo.save_message(pool, msg(3, "ещё входящее", minutes=20))
    await repo.save_message(pool, msg(1, "входящее, правка", minutes=0))  # старое не откатывает
    assert (await repo.get_chat(pool, PEER_ID))["last_incoming_at"] == BASE + timedelta(minutes=20)


async def test_upsert_chat_keeps_settings_and_connection(pool):
    await repo.upsert_chat(pool, CHAT)
    await pool.execute("UPDATE chats SET settings = $2 WHERE id = $1", PEER_ID, {"voice": False})
    await repo.upsert_chat(pool, {"id": PEER_ID, "type": "private", "first_name": "Аня"})

    chat = await repo.get_chat(pool, PEER_ID)
    assert chat["first_name"] == "Аня"
    assert chat["settings"] == {"voice": False}
    assert chat["business_connection_id"] == CONNECTION_ID


async def test_list_chats_latest_first(pool):
    await repo.save_message(pool, msg(1, "раз", minutes=0), chat=CHAT)
    await repo.save_message(pool, msg(2, "два", minutes=5))
    await repo.save_message(pool, msg(1, "три", minutes=30, chat_id=3003), chat=OTHER_CHAT)
    await repo.upsert_chat(pool, {"id": 4004, "type": "private", "first_name": "Пустой"})

    chats = await repo.list_chats(pool)
    assert [c["id"] for c in chats] == [3003, PEER_ID, 4004]
    assert chats[1]["message_count"] == 2
    assert chats[1]["last_message_at"] == BASE + timedelta(minutes=5)
    assert chats[2]["message_count"] == 0 and chats[2]["last_message_at"] is None
    assert [c["id"] for c in await repo.list_chats(pool, limit=1, offset=1)] == [PEER_ID]


async def test_find_chats_by_name_part(pool):
    await repo.upsert_chat(pool, CHAT)
    await repo.upsert_chat(pool, OTHER_CHAT)

    assert [c["id"] for c in await repo.find_chats(pool, "петр")] == [PEER_ID]
    assert [c["id"] for c in await repo.find_chats(pool, "@anna")] == [PEER_ID]
    assert [c["id"] for c in await repo.find_chats(pool, "Анна Петрова")] == [PEER_ID]
    assert await repo.find_chats(pool, "100%") == []


async def test_get_messages_period_and_last_n(pool):
    await repo.upsert_chat(pool, CHAT)
    for i in range(1, 6):
        await repo.save_message(pool, msg(i, f"сообщение {i}", minutes=i * 10))
    await repo.save_message(pool, msg(1, "чужой чат", chat_id=3003), chat=OTHER_CHAT)
    await repo.mark_deleted(pool, PEER_ID, [4])

    everything = await repo.get_messages(pool, PEER_ID)
    assert [m["message_id"] for m in everything] == [1, 2, 3, 4, 5]

    last_two = await repo.get_messages(pool, PEER_ID, limit=2)
    assert [m["message_id"] for m in last_two] == [4, 5]

    period = await repo.get_messages(
        pool, PEER_ID, since=BASE + timedelta(minutes=20), until=BASE + timedelta(minutes=40))
    assert [m["message_id"] for m in period] == [2, 3]

    alive = await repo.get_messages(pool, PEER_ID, limit=2, include_deleted=False)
    assert [m["message_id"] for m in alive] == [3, 5]


async def test_search_understands_russian_word_forms(pool):
    await repo.save_message(pool, msg(1, "Не люблю голосовые, пиши текстом", minutes=1), chat=CHAT)
    await repo.save_message(pool, msg(2, "Встретимся завтра", minutes=2))
    await repo.save_message(pool, msg(3, caption="голосовых тут нет", media_type="photo",
                                      minutes=3, chat_id=3003), chat=OTHER_CHAT)

    found = await repo.search_messages(pool, "голосовое")
    assert [(m["chat_id"], m["message_id"]) for m in found] == [(3003, 3), (PEER_ID, 1)]
    assert found[1]["chat_first_name"] == "Анна"
    assert "«голосовые»" in found[1]["headline"]

    assert [m["message_id"] for m in await repo.search_messages(pool, "встретиться")] == [2]
    assert await repo.search_messages(pool, "велосипед") == []


async def test_search_in_transcripts_one_chat_and_deleted(pool):
    await repo.save_message(pool, msg(1, media_type="voice", file_id="f"), chat=CHAT)
    await repo.set_transcript(pool, PEER_ID, 1, "Пришли, пожалуйста, договор до пятницы")
    await repo.save_message(pool, msg(1, "Договор подписан", minutes=5, chat_id=3003),
                            chat=OTHER_CHAT)

    assert len(await repo.search_messages(pool, "договоры")) == 2
    only = await repo.search_messages(pool, "договор", chat_id=PEER_ID)
    assert [(m["chat_id"], m["media_type"]) for m in only] == [(PEER_ID, "voice")]
    assert await repo.search_messages(pool, "договор пятница", chat_id=3003) == []
    assert len(await repo.search_messages(pool, "договор", limit=1)) == 1

    await repo.mark_deleted(pool, 3003, [1])
    assert len(await repo.search_messages(pool, "договор")) == 2
    assert len(await repo.search_messages(pool, "договор", include_deleted=False)) == 1


async def test_business_connection_upsert_and_owner_lookup(pool):
    row = {"id": CONNECTION_ID, "user_id": OWNER_ID, "user_chat_id": OWNER_ID, "is_enabled": True,
           "can_reply": True, "rights": {"can_reply": True}, "date": BASE}
    await repo.upsert_business_connection(pool, row)
    await repo.upsert_business_connection(pool, {**row, "is_enabled": False, "can_reply": False,
                                                 "rights": {}})

    saved = await repo.get_business_connection(pool, CONNECTION_ID)
    assert saved["user_id"] == OWNER_ID and saved["is_enabled"] is False and saved["rights"] == {}
    assert await repo.is_connection_owner(pool, OWNER_ID) is True
    assert await repo.is_connection_owner(pool, PEER_ID) is False
    assert await repo.get_business_connection(pool, "unknown") is None


async def test_templates_and_rules_tables_accept_rows(pool):
    template_id = await pool.fetchval(
        "INSERT INTO templates (name, text) VALUES ('Реквизиты', 'ИНН …') RETURNING id")
    await repo.upsert_chat(pool, CHAT)
    rule_id = await pool.fetchval(
        """
        INSERT INTO auto_rules (name, chat_id, match_type, pattern, active_from, active_to,
                                weekdays, template_id, cooldown_seconds)
        VALUES ('ночью', $1, 'keywords', 'цена, прайс', '22:00', '08:00', '{6,7}', $2, 600)
        RETURNING id
        """, PEER_ID, template_id)
    await pool.execute(
        "INSERT INTO auto_rule_state (rule_id, chat_id, last_fired_at) VALUES ($1, $2, now())",
        rule_id, PEER_ID)

    rule = await pool.fetchrow("SELECT * FROM auto_rules WHERE id = $1", rule_id)
    assert rule["is_enabled"] is True and rule["weekdays"] == [6, 7]
    try:
        await pool.execute("INSERT INTO templates (name, text) VALUES ('реквизиты', 'дубль')")
    except Exception as e:
        assert "templates_name_idx" in str(e)
    else:
        raise AssertionError("имя шаблона должно быть уникальным без учёта регистра")
