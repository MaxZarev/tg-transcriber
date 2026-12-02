"""Доступ к данным архива. Все функции первым аргументом берут пул или соединение asyncpg.

Строки сообщений, чатов и пользователей — обычные dict с ключами по именам колонок
(их собирает services/archive_rows.py; внешний импорт истории может собирать такие же).
"""

from contextlib import asynccontextmanager
from datetime import datetime

import asyncpg

DB = asyncpg.Pool | asyncpg.Connection


@asynccontextmanager
async def _transaction(db: DB):
    """Соединение внутри транзакции — из пула или уже выданное."""
    if isinstance(db, asyncpg.Pool):
        async with db.acquire() as conn, conn.transaction():
            yield conn
    else:
        async with db.transaction():
            yield db


# --- Бизнес-подключения -------------------------------------------------------

async def upsert_business_connection(db: DB, row: dict) -> None:
    """row: id, user_id, user_chat_id, is_enabled, can_reply, rights (dict), date."""
    await db.execute(
        """
        INSERT INTO business_connections
            (id, user_id, user_chat_id, is_enabled, can_reply, rights, date, updated_at)
        VALUES ($1, $2, $3, $4, $5, $6, $7, now())
        ON CONFLICT (id) DO UPDATE SET
            user_id = EXCLUDED.user_id,
            user_chat_id = EXCLUDED.user_chat_id,
            is_enabled = EXCLUDED.is_enabled,
            can_reply = EXCLUDED.can_reply,
            rights = EXCLUDED.rights,
            date = EXCLUDED.date,
            updated_at = now()
        """,
        row["id"], row["user_id"], row.get("user_chat_id"), row.get("is_enabled", True),
        row.get("can_reply", False), row.get("rights") or {}, row.get("date"),
    )


async def get_business_connection(db: DB, connection_id: str) -> asyncpg.Record | None:
    return await db.fetchrow("SELECT * FROM business_connections WHERE id = $1", connection_id)


async def is_connection_owner(db: DB, user_id: int) -> bool:
    """Пользователь — владелец хотя бы одного известного подключения (в том числе отключённого)."""
    return await db.fetchval(
        "SELECT EXISTS (SELECT 1 FROM business_connections WHERE user_id = $1)", user_id
    )


# --- Пользователи и чаты ------------------------------------------------------

async def upsert_user(db: DB, row: dict) -> None:
    """row: id, is_bot, first_name, last_name, username."""
    await db.execute(
        """
        INSERT INTO users (id, is_bot, first_name, last_name, username, updated_at)
        VALUES ($1, $2, $3, $4, $5, now())
        ON CONFLICT (id) DO UPDATE SET
            is_bot = EXCLUDED.is_bot,
            first_name = EXCLUDED.first_name,
            last_name = EXCLUDED.last_name,
            username = EXCLUDED.username,
            updated_at = now()
        """,
        row["id"], row.get("is_bot", False), row.get("first_name"), row.get("last_name"),
        row.get("username"),
    )


async def upsert_chat(db: DB, row: dict) -> None:
    """row: id, type, title, username, first_name, last_name, business_connection_id.

    Настройки чата и last_incoming_at не трогает.
    """
    await db.execute(
        """
        INSERT INTO chats
            (id, type, title, username, first_name, last_name, business_connection_id, updated_at)
        VALUES ($1, $2, $3, $4, $5, $6, $7, now())
        ON CONFLICT (id) DO UPDATE SET
            type = EXCLUDED.type,
            title = EXCLUDED.title,
            username = EXCLUDED.username,
            first_name = EXCLUDED.first_name,
            last_name = EXCLUDED.last_name,
            business_connection_id =
                COALESCE(EXCLUDED.business_connection_id, chats.business_connection_id),
            updated_at = now()
        """,
        row["id"], row["type"], row.get("title"), row.get("username"), row.get("first_name"),
        row.get("last_name"), row.get("business_connection_id"),
    )


async def get_chat(db: DB, chat_id: int) -> asyncpg.Record | None:
    return await db.fetchrow("SELECT * FROM chats WHERE id = $1", chat_id)


async def set_chat_setting(db: DB, chat_id: int, key: str, value) -> bool:
    """Ставит один флаг в chats.settings, остальные не трогает. False — чата в базе нет."""
    status = await db.execute(
        "UPDATE chats SET settings = settings || $2::jsonb, updated_at = now() WHERE id = $1",
        chat_id, {key: value},
    )
    return status.split()[-1] != "0"


_CHATS_WITH_ACTIVITY = """
    SELECT c.*, s.last_message_at, s.message_count
    FROM chats c
    LEFT JOIN LATERAL (
        SELECT max(m.date) AS last_message_at, count(*) AS message_count
        FROM messages m WHERE m.chat_id = c.id
    ) s ON true
"""


# Ограничение «только чаты этого владельца»: номер параметра подставляется в {n}.
# owner_id NULL — без ограничения (владелец из OWNER_USER_IDS видит весь архив).
_OWNER_SCOPE = """
    ({n}::bigint IS NULL OR c.business_connection_id IN (
        SELECT bc.id FROM business_connections bc WHERE bc.user_id = {n}))
"""


async def list_chats(
    db: DB, *, limit: int = 50, offset: int = 0, owner_id: int | None = None
) -> list[asyncpg.Record]:
    """Чаты, самые свежие сверху. К полям chats добавлены last_message_at и message_count.

    owner_id — показать только чаты бизнес-подключений этого владельца.
    """
    return await db.fetch(
        _CHATS_WITH_ACTIVITY + " WHERE " + _OWNER_SCOPE.format(n="$3")
        + " ORDER BY s.last_message_at DESC NULLS LAST, c.id LIMIT $1 OFFSET $2",
        limit, offset, owner_id,
    )


async def get_chat_with_activity(
    db: DB, chat_id: int, *, owner_id: int | None = None
) -> asyncpg.Record | None:
    """Чат по id с last_message_at и message_count; owner_id — как в list_chats."""
    return await db.fetchrow(
        _CHATS_WITH_ACTIVITY + " WHERE c.id = $1 AND " + _OWNER_SCOPE.format(n="$2"),
        chat_id, owner_id,
    )


async def find_chats(
    db: DB, query: str, *, limit: int = 20, owner_id: int | None = None
) -> list[asyncpg.Record]:
    """Чаты по части имени, фамилии, названия или @username (без учёта регистра)."""
    needle = query.strip().lstrip("@")
    pattern = "%" + needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    return await db.fetch(
        _CHATS_WITH_ACTIVITY
        + """
        WHERE concat_ws(' ', c.first_name, c.last_name, c.title, c.username) ILIKE $1
          AND """ + _OWNER_SCOPE.format(n="$3") + """
        ORDER BY s.last_message_at DESC NULLS LAST, c.id LIMIT $2
        """,
        pattern, limit, owner_id,
    )


async def set_chat_setting(db: DB, chat_id: int, key: str, value) -> bool:
    """Ставит флаг в chats.settings; value None — убрать ключ. False — чата нет в базе."""
    if value is None:
        status = await db.execute(
            "UPDATE chats SET settings = settings - $2::text, updated_at = now() WHERE id = $1",
            chat_id, key,
        )
    else:
        status = await db.execute(
            "UPDATE chats SET settings = settings || jsonb_build_object($2::text, $3::jsonb),"
            " updated_at = now() WHERE id = $1",
            chat_id, key, value,
        )
    return status.split()[-1] != "0"


async def get_owner_settings(db: DB, user_id: int) -> dict:
    """Общие настройки владельца (пустой dict, если ещё ничего не задано)."""
    return await db.fetchval(
        "SELECT settings FROM owner_settings WHERE user_id = $1", user_id) or {}


async def set_owner_setting(db: DB, user_id: int, key: str, value) -> None:
    await db.execute(
        """
        INSERT INTO owner_settings (user_id, settings)
        VALUES ($1, jsonb_build_object($2::text, $3::jsonb))
        ON CONFLICT (user_id) DO UPDATE SET
            settings = owner_settings.settings || EXCLUDED.settings, updated_at = now()
        """,
        user_id, key, value,
    )


# --- Сообщения ----------------------------------------------------------------

async def save_message(
    db: DB, message: dict, *, chat: dict | None = None, sender: dict | None = None
) -> int:
    """Сохраняет новое сообщение или обновляет уже известное. Возвращает messages.id.

    message — ключи по колонкам messages: chat_id, message_id, date обязательны;
    остальное по желанию (business_connection_id, from_user_id, sender_business_bot_id,
    is_outgoing, edit_date, text, caption, media_type, file_id, file_unique_id, duration,
    reply_to_message_id, transcript, source, raw).
    chat и sender — строки для upsert_chat / upsert_user; если чата ещё нет в базе, chat обязателен.

    Одна и та же пара (chat_id, message_id) — всегда одна строка, от бота она пришла или
    от юзербота:
    - если текст или подпись изменились, прежние уходят в message_versions;
    - расшифровка, file_id и прочие поля не затираются пустыми значениями;
    - запись юзербота не перезаписывает raw и source строки, полученной от бота;
    - входящее сообщение сдвигает chats.last_incoming_at.
    """
    source = message.get("source", "bot")
    async with _transaction(db) as conn:
        if chat is not None:
            await upsert_chat(conn, chat)
        if sender is not None:
            await upsert_user(conn, sender)

        old = await conn.fetchrow(
            "SELECT text, caption, date, edit_date FROM messages"
            " WHERE chat_id = $1 AND message_id = $2 FOR UPDATE",
            message["chat_id"], message["message_id"],
        )
        if old is not None and (old["text"], old["caption"]) != (
            message.get("text"), message.get("caption")
        ):
            await conn.execute(
                "INSERT INTO message_versions (chat_id, message_id, text, caption, edit_date)"
                " VALUES ($1, $2, $3, $4, $5)",
                message["chat_id"], message["message_id"], old["text"], old["caption"],
                old["edit_date"] or old["date"],
            )

        row_id = await conn.fetchval(
            """
            INSERT INTO messages (
                chat_id, message_id, business_connection_id, from_user_id,
                sender_business_bot_id, is_outgoing, date, edit_date, text, caption,
                media_type, file_id, file_unique_id, duration, reply_to_message_id,
                transcript, source, raw
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17, $18)
            ON CONFLICT (chat_id, message_id) DO UPDATE SET
                business_connection_id =
                    COALESCE(EXCLUDED.business_connection_id, messages.business_connection_id),
                from_user_id = COALESCE(EXCLUDED.from_user_id, messages.from_user_id),
                sender_business_bot_id =
                    COALESCE(EXCLUDED.sender_business_bot_id, messages.sender_business_bot_id),
                is_outgoing = EXCLUDED.is_outgoing,
                date = EXCLUDED.date,
                edit_date = COALESCE(EXCLUDED.edit_date, messages.edit_date),
                text = EXCLUDED.text,
                caption = EXCLUDED.caption,
                media_type = COALESCE(EXCLUDED.media_type, messages.media_type),
                file_id = COALESCE(EXCLUDED.file_id, messages.file_id),
                file_unique_id = COALESCE(EXCLUDED.file_unique_id, messages.file_unique_id),
                duration = COALESCE(EXCLUDED.duration, messages.duration),
                reply_to_message_id =
                    COALESCE(EXCLUDED.reply_to_message_id, messages.reply_to_message_id),
                transcript = COALESCE(messages.transcript, EXCLUDED.transcript),
                source = CASE WHEN messages.source = 'bot' THEN 'bot' ELSE EXCLUDED.source END,
                raw = CASE
                    WHEN messages.source = 'bot' AND EXCLUDED.source <> 'bot'
                        THEN COALESCE(messages.raw, EXCLUDED.raw)
                    ELSE COALESCE(EXCLUDED.raw, messages.raw)
                END,
                updated_at = now()
            RETURNING id
            """,
            message["chat_id"], message["message_id"], message.get("business_connection_id"),
            message.get("from_user_id"), message.get("sender_business_bot_id"),
            bool(message.get("is_outgoing", False)), message["date"], message.get("edit_date"),
            message.get("text"), message.get("caption"), message.get("media_type"),
            message.get("file_id"), message.get("file_unique_id"), message.get("duration"),
            message.get("reply_to_message_id"), message.get("transcript"), source,
            message.get("raw"),
        )

        if not message.get("is_outgoing", False):
            await conn.execute(
                """
                UPDATE chats SET last_incoming_at = GREATEST(last_incoming_at, $2)
                WHERE id = $1 AND (last_incoming_at IS NULL OR last_incoming_at < $2)
                """,
                message["chat_id"], message["date"],
            )
        return row_id


async def mark_deleted(
    db: DB, chat_id: int, message_ids: list[int], deleted_at: datetime | None = None
) -> int:
    """Помечает сообщения удалёнными (текст остаётся). Возвращает, сколько строк помечено."""
    status = await db.execute(
        """
        UPDATE messages SET deleted_at = COALESCE($3, now()), updated_at = now()
        WHERE chat_id = $1 AND message_id = ANY($2::int[]) AND deleted_at IS NULL
        """,
        chat_id, list(message_ids), deleted_at,
    )
    return int(status.split()[-1])


async def set_transcript(db: DB, chat_id: int, message_id: int, transcript: str) -> bool:
    """Записывает расшифровку голосового. False — такого сообщения в базе нет."""
    status = await db.execute(
        "UPDATE messages SET transcript = $3, updated_at = now()"
        " WHERE chat_id = $1 AND message_id = $2",
        chat_id, message_id, transcript,
    )
    return status.split()[-1] != "0"


async def get_message(db: DB, chat_id: int, message_id: int) -> asyncpg.Record | None:
    return await db.fetchrow(
        "SELECT * FROM messages WHERE chat_id = $1 AND message_id = $2", chat_id, message_id
    )


async def get_message_versions(db: DB, chat_id: int, message_id: int) -> list[asyncpg.Record]:
    """Прежние версии сообщения, от старых к новым."""
    return await db.fetch(
        "SELECT * FROM message_versions WHERE chat_id = $1 AND message_id = $2 ORDER BY id",
        chat_id, message_id,
    )


async def get_messages(
    db: DB,
    chat_id: int,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int | None = None,
    include_deleted: bool = True,
) -> list[asyncpg.Record]:
    """Сообщения чата по порядку времени.

    since/until — границы периода (since включительно, until не включая);
    limit — взять только последние N из подходящих.
    """
    return await db.fetch(
        """
        SELECT * FROM (
            SELECT * FROM messages
            WHERE chat_id = $1
              AND ($2::timestamptz IS NULL OR date >= $2)
              AND ($3::timestamptz IS NULL OR date < $3)
              AND ($5 OR deleted_at IS NULL)
            ORDER BY date DESC, message_id DESC
            LIMIT $4
        ) recent
        ORDER BY date, message_id
        """,
        chat_id, since, until, limit, include_deleted,
    )


async def search_messages(
    db: DB,
    query: str,
    *,
    chat_id: int | None = None,
    limit: int = 50,
    include_deleted: bool = True,
    owner_id: int | None = None,
) -> list[asyncpg.Record]:
    """Полнотекстовый поиск по-русски по тексту, подписям и расшифровкам, свежие сверху.

    Запрос — как в поисковике: слова через пробел (все должны встретиться), "фраза в кавычках",
    -исключение, or. Формы слов учитываются. chat_id — искать только в одном чате.
    К полям messages добавлены chat_type, chat_title, chat_first_name, chat_last_name,
    chat_username и headline — отрывок с найденными словами в «…».
    owner_id — искать только в чатах бизнес-подключений этого владельца.
    """
    return await db.fetch(
        """
        WITH q AS (SELECT websearch_to_tsquery('russian', $1) AS tsq),
        hits AS (
            SELECT m.* FROM messages m JOIN chats c ON c.id = m.chat_id, q
            WHERE m.tsv @@ q.tsq
              AND ($2::bigint IS NULL OR m.chat_id = $2)
              AND ($4 OR m.deleted_at IS NULL)
              AND """ + _OWNER_SCOPE.format(n="$5") + """
            ORDER BY m.date DESC, m.id DESC
            LIMIT $3
        )
        SELECT h.*,
               c.type AS chat_type, c.title AS chat_title, c.first_name AS chat_first_name,
               c.last_name AS chat_last_name, c.username AS chat_username,
               ts_headline(
                   'russian',
                   concat_ws(' ', h.text, h.caption, h.transcript),
                   (SELECT tsq FROM q),
                   'StartSel=«, StopSel=», MaxWords=30, MinWords=10'
               ) AS headline
        FROM hits h
        JOIN chats c ON c.id = h.chat_id
        ORDER BY h.date DESC, h.id DESC
        """,
        query, chat_id, limit, include_deleted, owner_id,
    )


async def export_messages(
    db: DB, chat_id: int, *, since: datetime | None = None, limit: int | None = None
) -> list[asyncpg.Record]:
    """Сообщения чата для выгрузки и выжимки, по порядку времени.

    Без raw и tsv; добавлены sender_first_name, sender_last_name, sender_username.
    since — с какого времени; limit — взять только последние N.
    """
    return await db.fetch(
        """
        SELECT * FROM (
            SELECT m.id, m.chat_id, m.message_id, m.business_connection_id, m.from_user_id,
                   m.sender_business_bot_id, m.is_outgoing, m.date, m.edit_date, m.text,
                   m.caption, m.media_type, m.file_id, m.file_unique_id, m.duration,
                   m.reply_to_message_id, m.transcript, m.deleted_at, m.source,
                   u.first_name AS sender_first_name, u.last_name AS sender_last_name,
                   u.username AS sender_username
            FROM messages m
            LEFT JOIN users u ON u.id = m.from_user_id
            WHERE m.chat_id = $1 AND ($2::timestamptz IS NULL OR m.date >= $2)
            ORDER BY m.date DESC, m.message_id DESC
            LIMIT $3
        ) recent
        ORDER BY date, message_id
        """,
        chat_id, since, limit,
    )


# --- Шаблоны ------------------------------------------------------------------
# owner_id — владелец шаблона. Общие шаблоны (owner_id NULL) видны всем владельцам.

async def list_templates(db: DB, owner_id: int) -> list[asyncpg.Record]:
    return await db.fetch(
        "SELECT * FROM templates WHERE owner_id = $1 OR owner_id IS NULL ORDER BY lower(name)",
        owner_id,
    )


async def get_template(db: DB, name: str, owner_id: int) -> asyncpg.Record | None:
    """Шаблон по имени без учёта регистра; свой важнее общего."""
    return await db.fetchrow(
        """
        SELECT * FROM templates
        WHERE lower(name) = lower($1) AND (owner_id = $2 OR owner_id IS NULL)
        ORDER BY owner_id NULLS LAST LIMIT 1
        """,
        name, owner_id,
    )


async def save_template(db: DB, name: str, text: str, owner_id: int) -> bool:
    """Создаёт шаблон или заменяет текст существующего. True — создан новый."""
    return await db.fetchval(
        """
        INSERT INTO templates (name, text, owner_id) VALUES ($1, $2, $3)
        ON CONFLICT ((COALESCE(owner_id, 0)), lower(name)) DO UPDATE SET
            name = EXCLUDED.name, text = EXCLUDED.text, updated_at = now()
        RETURNING (xmax = 0)
        """,
        name, text, owner_id,
    )


async def delete_template(db: DB, name: str, owner_id: int) -> bool:
    """Удаляет свой шаблон. False — такого нет (общие шаблоны отсюда не удаляются)."""
    status = await db.execute(
        "DELETE FROM templates WHERE lower(name) = lower($1) AND owner_id = $2", name, owner_id
    )
    return status.split()[-1] != "0"


# --- Автоответы ---------------------------------------------------------------
# owner_id — владелец правила. Общие правила (owner_id NULL) действуют у всех владельцев.

_RULES = """
    SELECT r.*, t.text AS template_text,
           c.first_name AS chat_first_name, c.last_name AS chat_last_name,
           c.title AS chat_title, c.username AS chat_username
    FROM auto_rules r
    LEFT JOIN templates t ON t.id = r.template_id
    LEFT JOIN chats c ON c.id = r.chat_id
"""


async def list_rules(db: DB, owner_id: int) -> list[asyncpg.Record]:
    """Все правила владельца (и общие) в порядке срабатывания: приоритет выше — раньше."""
    return await db.fetch(
        _RULES + " WHERE r.owner_id = $1 OR r.owner_id IS NULL ORDER BY r.priority DESC, r.id",
        owner_id,
    )


async def rules_for_chat(db: DB, chat_id: int, owner_id: int) -> list[asyncpg.Record]:
    """Включённые правила, которые могут сработать в этом чате, в порядке приоритета."""
    return await db.fetch(
        _RULES + """
        WHERE r.is_enabled
          AND (r.chat_id IS NULL OR r.chat_id = $1)
          AND (r.owner_id = $2 OR r.owner_id IS NULL)
        ORDER BY r.priority DESC, r.id
        """,
        chat_id, owner_id,
    )


async def add_rule(db: DB, row: dict) -> int:
    """row: name, owner_id, match_type, pattern, reply_text обязательны; остальное по желанию
    (chat_id, active_from, active_to, weekdays, cooldown_seconds, priority). Возвращает id."""
    weekdays = row.get("weekdays")
    return await db.fetchval(
        """
        INSERT INTO auto_rules (name, owner_id, chat_id, match_type, pattern, active_from,
                                active_to, weekdays, reply_text, cooldown_seconds, priority)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8::smallint[], $9, $10, $11)
        RETURNING id
        """,
        row["name"], row["owner_id"], row.get("chat_id"), row["match_type"], row["pattern"],
        row.get("active_from"), row.get("active_to"), list(weekdays) if weekdays else None,
        row["reply_text"], row.get("cooldown_seconds", 21600), row.get("priority", 0),
    )


async def set_rule_enabled(db: DB, rule_id: int, owner_id: int, enabled: bool) -> bool:
    """Включает или выключает своё правило. False — такого правила у владельца нет."""
    status = await db.execute(
        "UPDATE auto_rules SET is_enabled = $3, updated_at = now() WHERE id = $1 AND owner_id = $2",
        rule_id, owner_id, enabled,
    )
    return status.split()[-1] != "0"


async def delete_rule(db: DB, rule_id: int, owner_id: int) -> bool:
    status = await db.execute(
        "DELETE FROM auto_rules WHERE id = $1 AND owner_id = $2", rule_id, owner_id)
    return status.split()[-1] != "0"


async def claim_rule_fire(
    db: DB, rule_id: int, chat_id: int, now: datetime, cooldown_seconds: int
) -> bool:
    """Отмечает срабатывание правила в чате, если пауза с прошлого раза уже прошла.

    Проверка и запись — одним запросом, поэтому два сообщения подряд не дадут двух ответов.
    True — можно отвечать; False — пауза ещё идёт.
    """
    return bool(await db.fetchval(
        """
        INSERT INTO auto_rule_state (rule_id, chat_id, last_fired_at) VALUES ($1, $2, $3)
        ON CONFLICT (rule_id, chat_id) DO UPDATE SET last_fired_at = EXCLUDED.last_fired_at
        WHERE auto_rule_state.last_fired_at <= EXCLUDED.last_fired_at - make_interval(secs => $4)
        RETURNING true
        """,
        rule_id, chat_id, now, float(cooldown_seconds),
    ))
