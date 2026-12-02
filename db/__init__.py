"""Подключение к Postgres для архива переписки.

Архив — необязательная часть бота: если базы нет или она недоступна,
голосовые продолжают работать. Поэтому здесь ничего не бросает исключений
наружу: `Database.pool()` возвращает None, а причина уходит в лог.
"""

import json
import logging
import time

import asyncpg

from db.migrate import apply_migrations

logger = logging.getLogger(__name__)

# Как часто пробовать подключиться заново, если база недоступна (секунды).
RECONNECT_INTERVAL = 30


async def _init_connection(conn: asyncpg.Connection) -> None:
    """jsonb читаем и пишем как обычные dict/list."""
    for typename in ("json", "jsonb"):
        await conn.set_type_codec(
            typename,
            encoder=lambda value: json.dumps(value, ensure_ascii=False),
            decoder=json.loads,
            schema="pg_catalog",
        )


async def create_pool(dsn: str, **kwargs) -> asyncpg.Pool:
    """Пул соединений с настроенным jsonb. Принимает postgres:// и postgresql://."""
    kwargs.setdefault("min_size", 1)
    kwargs.setdefault("max_size", 5)
    kwargs.setdefault("command_timeout", 30)
    kwargs.setdefault("timeout", 10)
    return await asyncpg.create_pool(dsn, init=_init_connection, **kwargs)


class Database:
    """Ленивый пул: создаётся при старте, а если база была недоступна — при следующих обращениях."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._pool: asyncpg.Pool | None = None
        self._next_attempt = 0.0

    async def connect(self) -> bool:
        """Создаёт пул и применяет миграции. False — база недоступна (ошибка в логе)."""
        if self._pool is not None:
            return True
        self._next_attempt = time.monotonic() + RECONNECT_INTERVAL
        pool = None
        try:
            pool = await create_pool(self._dsn)
            applied = await apply_migrations(pool)
            if applied:
                logger.info("Архив: применены миграции %s", ", ".join(applied))
        except Exception as e:
            # Текст ошибки asyncpg не содержит пароля из адреса базы.
            logger.error("Архив: база недоступна, сообщения пока не сохраняются: %s: %s",
                         type(e).__name__, e)
            if pool is not None:
                await pool.close()
            return False
        self._pool = pool
        logger.info("Архив: база подключена")
        return True

    async def pool(self) -> asyncpg.Pool | None:
        """Пул или None, если базы сейчас нет. Повторные попытки — не чаще RECONNECT_INTERVAL."""
        if self._pool is None and time.monotonic() >= self._next_attempt:
            await self.connect()
        return self._pool

    async def close(self) -> None:
        if self._pool is not None:
            pool, self._pool = self._pool, None
            await pool.close()
