"""Migration 003: JSONB values repaired to objects, and the database refuses a string.

The repair functions are exercised on hand-built values inside a rolled-back
transaction, so the test never depends on what the test database holds. The
constraint checks read the live schema, which must be at head.

Requires: make up, then make migrate-test.
"""

from __future__ import annotations

import importlib.util
import json
import uuid
from pathlib import Path

import asyncpg
import pytest

from tests.conftest import TEST_LABELS

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "services"
    / "api"
    / "migrations"
    / "versions"
    / "003_jsonb_objects.py"
)


def _load_migration():
    spec = importlib.util.spec_from_file_location("migration_003", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


migration = _load_migration()

SQL_OBJECT_COLUMNS = """
    SELECT c.table_name, c.column_name
    FROM information_schema.columns c
    JOIN information_schema.tables t
      ON t.table_schema = c.table_schema AND t.table_name = c.table_name
    WHERE c.table_schema = 'public'
      AND t.table_type = 'BASE TABLE'
      AND c.data_type = 'jsonb'
      AND c.column_name IN ('labels', 'evidence')
"""

SQL_HAS_OBJECT_CHECK = """
    SELECT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = $1::regclass
          AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%jsonb_typeof(' || $2 || ')%''object''%'
    )
"""


@pytest.fixture
async def repair_conn(db_pool):
    """A connection with the migration's repair functions, rolled back after."""
    async with db_pool.acquire() as conn:
        tx = conn.transaction()
        await tx.start()
        await conn.execute(migration.SQL_CREATE_UNWRAP)
        await conn.execute(migration.SQL_CREATE_COLLAPSE)
        yield conn
        await tx.rollback()


async def _unwrap(conn, literal: str):
    return await conn.fetchval(f"SELECT {migration.UNWRAP_FN}($1::text::jsonb)", literal)


async def _collapse(conn, literal: str):
    return await conn.fetchval(f"SELECT {migration.COLLAPSE_FN}($1::text::jsonb)", literal)


class TestUnwrap:
    async def test_string_scalar_becomes_its_object(self, repair_conn):
        stored = json.dumps(json.dumps({"identifier_cluster_id": "ic-1"}))
        assert await _unwrap(repair_conn, stored) == {"identifier_cluster_id": "ic-1"}

    async def test_unwraps_every_layer(self, repair_conn):
        stored = json.dumps(json.dumps(json.dumps({"a": 1})))
        assert await _unwrap(repair_conn, stored) == {"a": 1}

    async def test_object_and_array_untouched(self, repair_conn):
        assert await _unwrap(repair_conn, '{"a": 1}') == {"a": 1}
        assert await _unwrap(repair_conn, '[{"name": "x"}]') == [{"name": "x"}]

    async def test_string_that_is_not_json_is_left_for_the_constraint(self, repair_conn):
        assert await _unwrap(repair_conn, '"not json"') == "not json"

    async def test_text_that_parses_as_a_scalar_stays_text(self, repair_conn):
        """Only serialiser output is unwrapped; "5" stored as text stays the string "5"."""
        assert await _unwrap(repair_conn, '"5"') == "5"
        assert await _unwrap(repair_conn, '"true"') == "true"


class TestCollapse:
    async def test_merge_array_becomes_one_object(self, repair_conn):
        """`'"{...}"'::jsonb || '{...}'::jsonb` builds an array; later keys win."""
        stored = json.dumps([json.dumps({"a": 1, "b": 1}), {"b": 2}, {"c": 3}])
        assert await _collapse(repair_conn, stored) == {"a": 1, "b": 2, "c": 3}

    async def test_string_wrapping_a_merge_array(self, repair_conn):
        stored = json.dumps(json.dumps([{"a": 1}, {"b": 2}]))
        assert await _collapse(repair_conn, stored) == {"a": 1, "b": 2}

    async def test_object_untouched(self, repair_conn):
        assert await _collapse(repair_conn, '{"a": 1}') == {"a": 1}

    async def test_array_holding_a_non_object_is_refused(self, repair_conn):
        with pytest.raises(asyncpg.PostgresError):
            await _collapse(repair_conn, '[{"a": 1}, 5]')


class TestConstraints:
    async def test_every_labels_and_evidence_column_requires_an_object(self, db_pool):
        async with db_pool.acquire() as conn:
            columns = await conn.fetch(SQL_OBJECT_COLUMNS)
            missing = [
                f"{r['table_name']}.{r['column_name']}"
                for r in columns
                if not await conn.fetchval(SQL_HAS_OBJECT_CHECK, r["table_name"], r["column_name"])
            ]
        assert columns, "no labels/evidence columns found; is the schema migrated?"
        assert not missing, f"no jsonb_typeof(...) = 'object' check on: {missing}"

    async def test_string_label_is_refused(self, db_pool, make_topic):
        topic_id = await make_topic(name="JSONB constraint topic")
        async with db_pool.acquire() as conn:
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(
                    "UPDATE topics SET labels = to_jsonb($2::text) WHERE id = $1",
                    topic_id,
                    json.dumps(TEST_LABELS),
                )

    async def test_null_evidence_is_still_allowed(self, db_pool, make_topic):
        """discovered_sources.evidence is nullable; the check must not change that."""
        topic_id = await make_topic(name="JSONB nullable evidence topic")
        async with db_pool.acquire() as conn:
            await conn.execute(
                """INSERT INTO discovered_sources
                       (id, topic_id, platform, domain_or_handle, discovery_method, evidence, labels)
                   VALUES ($1, $2, 'web', $3, 'snowball', NULL, $4)""",
                str(uuid.uuid4()),
                topic_id,
                f"https://{uuid.uuid4().hex[:8]}.example.com",
                TEST_LABELS,
            )
