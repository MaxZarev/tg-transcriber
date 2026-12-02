-- Шаблоны принадлежат владельцу: если бота подключит ещё кто-то, он не увидит и не изменит чужие.
-- owner_id NULL — общий шаблон (например, добавленный напрямую в базу).
ALTER TABLE templates ADD COLUMN owner_id bigint;
DROP INDEX templates_name_idx;
CREATE UNIQUE INDEX templates_name_idx ON templates (COALESCE(owner_id, 0), lower(name));
