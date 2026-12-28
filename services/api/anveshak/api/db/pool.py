"""PostgreSQL connection pool and FastAPI dependency."""

from __future__ import annotations

import asyncio
from typing import AsyncGenerator

import asyncpg
import structlog
from anveshak.db import DBConnection, create_db_pool

from ..settings import settings

log = structlog.get_logger(__name__)

_pool: asyncpg.Pool | None = None


async def create_pool() -> asyncpg.Pool:
    global _pool
    _pool = await create_db_pool(
        settings.postgres_url,
        min_size=2,
        max_size=settings.postgres_pool_size,
        # Issue #83: JIT compilation took 5s of a 15s overview query. API
        # queries are short and index-backed, so compiling them never pays off.
        server_settings={"jit": "off"},
    )
    log.info("database.pool_created", max_size=settings.postgres_pool_size)
    return _pool


async def close_pool() -> None:
    global _pool
    if _pool:
        await _pool.close()
        log.info("database.pool_closed")


async def get_db() -> AsyncGenerator[DBConnection, None]:
    """FastAPI dependency — yields a connection from the pool."""
    if _pool is None:
        # Only reachable if a route runs before the lifespan handler called
        # init_pool(). Say so, rather than raising AttributeError on None.
        raise RuntimeError("DB pool not initialised — init_pool() never ran")
    async with _pool.acquire() as conn:
        yield conn


def get_pool() -> asyncpg.Pool | None:
    """Return the raw pool (used by WebSocket handlers that can't use Depends)."""
    return _pool


def require_pool() -> asyncpg.Pool:
    """Return the pool, or fail loudly if the lifespan never initialised it.

    get_pool() stays Optional for callers that legitimately probe for a pool.
    Routes that hand the pool straight to a repository function want this
    instead: passing None through surfaces as an AttributeError deep inside the
    query helper, several frames from the actual cause.
    """
    if _pool is None:
        raise RuntimeError("DB pool not initialised - init_pool() never ran")
    return _pool


async def create_pool_with_retry(
    dsn: str,
    max_retries: int = 5,
    backoff_base: float = 2.0,
    **kwargs,
) -> asyncpg.Pool:
    """Create asyncpg pool with exponential backoff on connection failure.

    Prevents permanent failure if Postgres is slow to start. Each attempt goes
    through create_db_pool, so the pool carries the one JSONB codec.
    """
    last_exc: Exception | None = None
    for attempt in range(1, max_retries + 1):
        try:
            pool = await create_db_pool(dsn, **kwargs)
            if attempt > 1:
                log.info("database.pool_retry_succeeded", attempt=attempt)
            return pool
        except Exception as exc:
            last_exc = exc
            if attempt < max_retries:
                delay = backoff_base ** (attempt - 1)
                log.warning(
                    "database.pool_retry",
                    attempt=attempt,
                    max_retries=max_retries,
                    delay_s=delay,
                    error=str(exc),
                )
                await asyncio.sleep(delay)
    raise last_exc  # type: ignore[misc]
