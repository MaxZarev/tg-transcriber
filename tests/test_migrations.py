"""Миграции на чистой базе и повторный прогон."""

import asyncio

from db.migrate import apply_migrations, migration_files

EXPECTED_TABLES = {
    "schema_migrations", "business_connections", "users", "chats", "messages",
    "message_versions", "templates", "auto_rules", "auto_rule_state", "owner_settings",
}


async def _tables(pool) -> set[str]:
    rows = await pool.fetch("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    return {r["tablename"] for r in rows}


async def test_migrations_on_clean_database(empty_pool):
    applied = await apply_migrations(empty_pool)

    assert applied == [p.stem for p in migration_files()]
    assert applied[0] == "0001_init"
    assert await _tables(empty_pool) == EXPECTED_TABLES
    versions = await empty_pool.fetch("SELECT version FROM schema_migrations ORDER BY version")
    assert [r["version"] for r in versions] == applied


async def test_second_run_applies_nothing(empty_pool):
    await apply_migrations(empty_pool)
    assert await apply_migrations(empty_pool) == []
    assert await empty_pool.fetchval("SELECT count(*) FROM schema_migrations") == len(
        migration_files())


async def test_parallel_runs_do_not_conflict(empty_pool):
    results = await asyncio.gather(*(apply_migrations(empty_pool) for _ in range(3)))
    assert sorted(len(r) for r in results) == [0, 0, len(migration_files())]


async def test_failed_migration_is_rolled_back(empty_pool, tmp_path):
    (tmp_path / "0001_ok.sql").write_text("CREATE TABLE ok_table (id int);")
    (tmp_path / "0002_bad.sql").write_text("CREATE TABLE half (id int); SELECT * FROM no_such;")

    try:
        await apply_migrations(empty_pool, tmp_path)
    except Exception:
        pass
    else:
        raise AssertionError("сломанная миграция должна была упасть")

    assert await _tables(empty_pool) == {"schema_migrations", "ok_table"}
    # блокировка отпущена: следующий прогон не зависает и снова упирается в ту же миграцию
    (tmp_path / "0002_bad.sql").write_text("CREATE TABLE half (id int);")
    assert await apply_migrations(empty_pool, tmp_path) == ["0002_bad"]


async def test_messages_have_search_and_period_indexes(pool):
    rows = await pool.fetch("SELECT indexdef FROM pg_indexes WHERE tablename = 'messages'")
    defs = " ".join(r["indexdef"] for r in rows)
    assert "USING gin (tsv)" in defs
    assert "(chat_id, date)" in defs
    assert "UNIQUE" in defs and "(chat_id, message_id)" in defs
