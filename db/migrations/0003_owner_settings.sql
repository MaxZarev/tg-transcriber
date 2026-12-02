-- Общие настройки владельца (не привязанные к чату), по флагам — как chats.settings.
-- Сейчас: voice_to_text — заменять мои голосовые текстом во всех чатах, где чат не решил иначе.
CREATE TABLE owner_settings (
    user_id     bigint PRIMARY KEY,              -- владелец бизнес-подключения
    settings    jsonb NOT NULL DEFAULT '{}'::jsonb,
    updated_at  timestamptz NOT NULL DEFAULT now()
);
