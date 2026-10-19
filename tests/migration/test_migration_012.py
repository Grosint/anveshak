"""Migration 012 tests - unwrap double-encoded JSONB.

Rows the API wrote before #65 hold JSON strings where objects belong. The
migration's UPDATE runs here inside a transaction that is rolled back, so it
is exercised against the real schema without touching what is stored.

Requires: make up (PostgreSQL running with migrations applied)
"""

from __future__ import annotations

import importlib.util
import json
import uuid
from pathlib import Path
from types import ModuleType

import pytest

pytestmark = [pytest.mark.migration, pytest.mark.asyncio]

MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "services"
    / "api"
    / "migrations"
    / "versions"
    / "012_unwrap_double_encoded_jsonb.py"
)


def _migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_012", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _insert(conn, details: str) -> str:
    """An audit_trail row with details stored exactly as given."""
    row_id = str(uuid.uuid4())
    await conn.execute(
        "INSERT INTO audit_trail (id, user_id, action, resource_type, resource_id, details) "
        "VALUES ($1, 'user-012', 'test.migration_012', 'test', $1, $2::jsonb)",
        row_id,
        details,
    )
    return row_id


async def _unwrap_and_read(conn, row_id: str) -> tuple[str, str]:
    await conn.execute(_migration().unwrap_sql("audit_trail", "details"))
    row = await conn.fetchrow(
        "SELECT jsonb_typeof(details) AS kind, details::text AS text FROM audit_trail "
        "WHERE id = $1",
        row_id,
    )
    return row["kind"], row["text"]


async def test_a_double_encoded_object_is_unwrapped(db_conn):
    row_id = await _insert(db_conn, json.dumps(json.dumps({"situation_id": "s-1"})))

    kind, text = await _unwrap_and_read(db_conn, row_id)

    assert kind == "object"
    assert json.loads(text) == {"situation_id": "s-1"}


async def test_a_double_encoded_array_is_unwrapped(db_conn):
    row_id = await _insert(db_conn, json.dumps(json.dumps(["a", "b"])))

    kind, _ = await _unwrap_and_read(db_conn, row_id)

    assert kind == "array"


async def test_an_object_is_left_as_it_is(db_conn):
    row_id = await _insert(db_conn, json.dumps({"situation_id": "s-1"}))

    kind, text = await _unwrap_and_read(db_conn, row_id)

    assert kind == "object"
    assert json.loads(text) == {"situation_id": "s-1"}


async def test_a_plain_string_is_left_as_it_is(db_conn):
    """A string that is not itself JSON would fail the cast, so it is not touched."""
    row_id = await _insert(db_conn, json.dumps("not json at all"))

    kind, text = await _unwrap_and_read(db_conn, row_id)

    assert kind == "string"
    assert json.loads(text) == "not json at all"
