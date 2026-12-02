-- Автоответы: правило принадлежит владельцу (как шаблоны), пауза по умолчанию — 6 часов.
-- owner_id NULL — общее правило (добавленное напрямую в базу), действует у всех владельцев.
ALTER TABLE auto_rules ADD COLUMN owner_id bigint;
ALTER TABLE auto_rules ALTER COLUMN cooldown_seconds SET DEFAULT 21600;
