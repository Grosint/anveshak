"""Shared asyncpg pool creation with the one JSONB codec.

Every process MUST open its pool through create_db_pool(), never through a raw
asyncpg.create_pool() or asyncpg.connect(). tests/contracts/test_single_db_pool.py
enforces this.

The JSONB contract (ADR 0012): Python objects in, Python objects out. A json or
jsonb parameter is the object itself, a dict or a list, never a string holding
JSON. The codec serialises it once. A caller that serialises it first stores a
JSON string scalar instead of an object, so `labels->>'key'` returns NULL and
every query keyed on a field of the value fails silently. The encoder refuses a
str for that reason, which turns the mistake into a TypeError at the call site.
"""

from __future__ import annotations

import json
from typing import Any, TypeAlias, Union

import asyncpg
import asyncpg.pool

# Annotate every function that takes a connection with this, not with
# asyncpg.Connection.
#
# `async with pool.acquire() as conn` yields a PoolConnectionProxy, not a
# Connection. The proxy forwards every Connection method at runtime, so the code
# works either way, but a bare `conn: asyncpg.Connection` annotation is a lie
# that pyright reports at each of the call sites.
DBConnection: TypeAlias = Union[asyncpg.Connection, asyncpg.pool.PoolConnectionProxy]

PRE_SERIALISED_MESSAGE = "jsonb parameter is pre-serialised JSON; pass the object"


def encode_json(value: Any) -> str:
    """Serialise a json or jsonb parameter, refusing pre-serialised JSON.

    A str here is almost always the output of json.dumps or model_dump_json.
    Passing it through would store a JSON string scalar, the double-encoding
    bug ADR 0012 removes. No column in the schema holds a bare string scalar,
    so refusing every str costs nothing legitimate.
    """
    if isinstance(value, str):
        raise TypeError(PRE_SERIALISED_MESSAGE)
    return json.dumps(value)


async def init_connection(conn: DBConnection) -> None:
    """Register the json and jsonb codecs on a new connection."""
    for type_name in ("json", "jsonb"):
        await conn.set_type_codec(
            type_name,
            encoder=encode_json,
            decoder=json.loads,
            schema="pg_catalog",
        )


async def create_db_pool(
    postgres_url: str,
    min_size: int = 2,
    max_size: int = 5,
    **kwargs: Any,
) -> asyncpg.Pool:
    """Create an asyncpg pool with the JSONB codec on every connection.

    Extra keyword arguments (server_settings, command_timeout, ...) pass through
    to asyncpg.create_pool. `init` is not accepted: the codec is the init.
    """
    if "init" in kwargs:
        raise TypeError("create_db_pool owns init; it registers the JSONB codec")
    url = postgres_url.replace("+asyncpg", "")
    return await asyncpg.create_pool(
        url,
        min_size=min_size,
        max_size=max_size,
        init=init_connection,
        **kwargs,
    )
