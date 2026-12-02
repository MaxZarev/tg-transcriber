-- Архив переписки: первая версия схемы.
-- Имена таблиц и полей — контракт для команд, автоответов и внешнего импорта истории.

CREATE TABLE business_connections (
    id            text PRIMARY KEY,
    user_id       bigint NOT NULL,              -- владелец подключения
    user_chat_id  bigint,                       -- личный чат владельца с ботом
    is_enabled    boolean NOT NULL DEFAULT true,
    can_reply     boolean NOT NULL DEFAULT false,
    rights        jsonb NOT NULL DEFAULT '{}'::jsonb,
    date          timestamptz,
    updated_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX business_connections_user_id_idx ON business_connections (user_id);

CREATE TABLE users (
    id          bigint PRIMARY KEY,
    is_bot      boolean NOT NULL DEFAULT false,
    first_name  text,
    last_name   text,
    username    text,
    updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE chats (
    id                      bigint PRIMARY KEY,  -- id в формате Bot API (группы: -100…)
    type                    text NOT NULL,
    title                   text,
    username                text,
    first_name              text,
    last_name               text,
    business_connection_id  text,
    last_incoming_at        timestamptz,         -- последнее входящее: окно 24 ч для ответа
    settings                jsonb NOT NULL DEFAULT '{}'::jsonb,  -- настройки чата по флагам
    updated_at              timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE messages (
    id                      bigserial PRIMARY KEY,
    chat_id                 bigint NOT NULL REFERENCES chats (id),
    message_id              integer NOT NULL,
    business_connection_id  text,
    from_user_id            bigint,
    sender_business_bot_id  bigint,              -- сообщение отправил бот от имени владельца
    is_outgoing             boolean NOT NULL DEFAULT false,  -- моё (владельца) сообщение
    date                    timestamptz NOT NULL,
    edit_date               timestamptz,
    text                    text,
    caption                 text,
    media_type              text,
    file_id                 text,
    file_unique_id          text,
    duration                integer,
    reply_to_message_id     integer,
    transcript              text,
    deleted_at              timestamptz,
    source                  text NOT NULL DEFAULT 'bot' CHECK (source IN ('bot', 'userbot')),
    raw                     jsonb,               -- полный объект сообщения от источника source
    created_at              timestamptz NOT NULL DEFAULT now(),
    updated_at              timestamptz NOT NULL DEFAULT now(),
    tsv                     tsvector GENERATED ALWAYS AS (
        to_tsvector(
            'russian',
            coalesce(text, '') || ' ' || coalesce(caption, '') || ' ' || coalesce(transcript, '')
        )
    ) STORED,
    UNIQUE (chat_id, message_id)
);
CREATE INDEX messages_chat_date_idx ON messages (chat_id, date);
CREATE INDEX messages_tsv_idx ON messages USING gin (tsv);

-- Прежние версии текста. edit_date — с какого момента эта версия была актуальна
-- (время прошлой правки или время отправки, если это первоначальный текст).
CREATE TABLE message_versions (
    id           bigserial PRIMARY KEY,
    chat_id      bigint NOT NULL,
    message_id   integer NOT NULL,
    text         text,
    caption      text,
    edit_date    timestamptz,
    recorded_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX message_versions_message_idx ON message_versions (chat_id, message_id);

CREATE TABLE templates (
    id          bigserial PRIMARY KEY,
    name        text NOT NULL,                   -- имя для команды «.t <имя>»
    text        text NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX templates_name_idx ON templates (lower(name));

CREATE TABLE auto_rules (
    id                bigserial PRIMARY KEY,
    name              text NOT NULL,
    is_enabled        boolean NOT NULL DEFAULT true,
    chat_id           bigint REFERENCES chats (id) ON DELETE CASCADE,  -- NULL — все чаты
    match_type        text NOT NULL DEFAULT 'keywords' CHECK (match_type IN ('keywords', 'regex')),
    pattern           text NOT NULL,             -- keywords: слова/фразы через запятую; regex: выражение
    active_from       time,                      -- NULL — круглосуточно; from > to — через полночь
    active_to         time,
    weekdays          smallint[],                -- дни ISO 1..7 (1 — понедельник); NULL — все дни
    timezone          text NOT NULL DEFAULT 'Europe/Moscow',
    reply_text        text,
    template_id       bigint REFERENCES templates (id) ON DELETE SET NULL,
    cooldown_seconds  integer NOT NULL DEFAULT 3600 CHECK (cooldown_seconds >= 0),  -- пауза в одном чате
    priority          integer NOT NULL DEFAULT 0,
    created_at        timestamptz NOT NULL DEFAULT now(),
    updated_at        timestamptz NOT NULL DEFAULT now()
);

-- Когда правило последний раз сработало в чате (для паузы между срабатываниями).
CREATE TABLE auto_rule_state (
    rule_id        bigint NOT NULL REFERENCES auto_rules (id) ON DELETE CASCADE,
    chat_id        bigint NOT NULL,
    last_fired_at  timestamptz NOT NULL,
    PRIMARY KEY (rule_id, chat_id)
);
