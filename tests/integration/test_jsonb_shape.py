"""JSONB values are stored as objects, never as JSON string scalars (ADR 0012).

Every service pool registers a codec that serialises a jsonb parameter. A writer
that also serialises it first stores a JSON string scalar: `'"{...}"'::jsonb`.
Postgres accepts that, so nothing fails, but `evidence->>'identifier_cluster_id'`
returns NULL and every query keyed on a field of the value silently matches
nothing. The visible symptom was the identifier_convergence signal for one
Telegram handle re-firing every five minutes, because the 24h dedup lookup on
`evidence->>'identifier_cluster_id'` never found the earlier signal.

These tests run on create_db_pool, the pool every service uses, and drive the
real writer functions. A raw asyncpg pool, which the suite used before, has no
codec, so json.dumps was the correct thing to pass there and the bug stayed
invisible.

Requires: make up (anveshak_test DB migrated).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from tests.conftest import TEST_ORG_ID, insert_content_item

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture
async def db_pool():
    """The production pool. Replaced by the root conftest's once it uses create_db_pool."""
    from anveshak.db import create_db_pool

    from tests.conftest import POSTGRES_URL

    try:
        pool = await create_db_pool(POSTGRES_URL, min_size=1, max_size=3)
    except Exception:
        pytest.skip("PostgreSQL not available")
    yield pool
    await pool.close()

SQL_TYPEOF = "SELECT jsonb_typeof({col}) FROM {table} WHERE {key} = $1"

SQL_INSERT_IDENTIFIER_CLUSTER = """
    INSERT INTO identifier_clusters
        (id, topic_id, identifier_type, identifier_value,
         source_count, content_item_count, first_seen_at, last_seen_at)
    VALUES ($1, $2, 'TELEGRAM_HANDLE', $3, 2, 2, $4, $4)
"""

SQL_INSERT_IDENTIFIER_CLUSTER_ITEM = """
    INSERT INTO identifier_cluster_items (identifier_cluster_id, content_item_id, source_id)
    VALUES ($1, $2, $3)
"""

SQL_IDENTIFIER_SIGNALS = """
    SELECT id, jsonb_typeof(evidence) AS evidence_type, jsonb_typeof(labels) AS labels_type,
           evidence->>'identifier_cluster_id' AS identifier_cluster_id
    FROM signals
    WHERE topic_id = $1 AND signal_type = 'identifier_convergence'
"""


async def _typeof(pool, table: str, col: str, key_value: str, key: str = "id") -> str | None:
    async with pool.acquire() as conn:
        return await conn.fetchval(SQL_TYPEOF.format(col=col, table=table, key=key), key_value)


async def _noop_broadcast(payload: dict) -> None:
    pass


async def _seed_breaching_identifier_cluster(db_pool, make_topic, make_source) -> tuple[str, str]:
    topic_id = await make_topic(name="JSONB shape identifier topic")
    sources = [
        await make_source(name="India Express", platform="web"),
        await make_source(name="NDTV", platform="web"),
    ]
    cluster_id = str(uuid.uuid4())
    now = datetime.now(UTC)
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE topics SET identifier_signal_threshold = 2 WHERE id = $1", topic_id
        )
        await conn.execute(SQL_INSERT_IDENTIFIER_CLUSTER, cluster_id, topic_id, "gupta_rekha", now)
    for n, source_id in enumerate(sources):
        item_id = await insert_content_item(
            db_pool, topic_id, source_id, f"Contact @gupta_rekha on Telegram {uuid.uuid4()} {n}"
        )
        async with db_pool.acquire() as conn:
            await conn.execute(SQL_INSERT_IDENTIFIER_CLUSTER_ITEM, cluster_id, item_id, source_id)
    return topic_id, cluster_id


class TestIdentifierSignalDedup:
    async def test_two_cycles_fire_one_signal(self, db_pool, make_topic, make_source):
        """The reported bug: every 5-minute cycle fired a fresh duplicate."""
        from anveshak.analyst.identifier_signals import check_identifier_signals

        topic_id, cluster_id = await _seed_breaching_identifier_cluster(
            db_pool, make_topic, make_source
        )

        await check_identifier_signals(db_pool, _noop_broadcast)
        await check_identifier_signals(db_pool, _noop_broadcast)

        async with db_pool.acquire() as conn:
            rows = await conn.fetch(SQL_IDENTIFIER_SIGNALS, topic_id)
        assert len(rows) == 1, f"expected one identifier signal, got {len(rows)}"
        assert rows[0]["evidence_type"] == "object"
        assert rows[0]["labels_type"] == "object"
        assert rows[0]["identifier_cluster_id"] == cluster_id


class TestWritersStoreObjects:
    async def test_multi_source_signal_evidence(self, db_pool, make_topic):
        from anveshak.analyst.signal_engine import fire_signal

        topic_id = await make_topic(name="JSONB shape signal topic")
        cluster_id = str(uuid.uuid4())
        async with db_pool.acquire() as conn:
            await conn.execute(
                """INSERT INTO narrative_clusters (id, topic_id, label, created_at, updated_at, labels)
                   VALUES ($1, $2, 'shape', NOW(), NOW(), $3)""",
                cluster_id,
                topic_id,
                {"classification": "OPEN", "domain": "osint", "owner_org": "anveshak"},
            )
            signal_id = await fire_signal(conn, topic_id, cluster_id, "shape", 3, datetime.now(UTC))
        assert signal_id is not None
        assert await _typeof(db_pool, "signals", "evidence", signal_id) == "object"
        assert await _typeof(db_pool, "signals", "labels", signal_id) == "object"

    async def test_social_ingest_labels(self, db_pool, make_topic, make_source):
        from anveshak.social.adapters.base import RawItem
        from anveshak.social.ingest import ingest_raw_item

        topic_id = await make_topic(name="JSONB shape social topic")
        handle = f"r/shape-{uuid.uuid4().hex[:8]}"
        await make_source(name="Shape subreddit", url_or_handle=handle, platform="reddit")
        url = f"https://reddit.com/r/shape/{uuid.uuid4().hex}"
        raw = RawItem(
            raw_text=f"Protest call spreading across districts tonight {uuid.uuid4()}",
            url=url,
            platform="reddit",
            captured_at=datetime.now(UTC),
            source_handle=handle,
            media_urls=[],
            engagement={"score": 12},
        )

        inserted = await ingest_raw_item(
            raw, topic_id, db_pool, AsyncMock(), "reddit-v1", org_id=TEST_ORG_ID
        )

        assert inserted
        assert await _typeof(db_pool, "content_items", "labels", url, key="url") == "object"

    async def test_audit_trail(self, db_pool):
        from anveshak.api.db.audit import log_action

        resource_id = f"shape-{uuid.uuid4()}"
        async with db_pool.acquire() as conn:
            await log_action(conn, "user-shape", "test", "topic", resource_id, {"k": "v"})
        assert await _typeof(db_pool, "audit_trail", "details", resource_id, "resource_id") == (
            "object"
        )
        assert await _typeof(db_pool, "audit_trail", "labels", resource_id, "resource_id") == (
            "object"
        )
        async with db_pool.acquire() as conn:
            await conn.execute("DELETE FROM audit_trail WHERE resource_id = $1", resource_id)

    async def test_failed_job(self, db_pool):
        from anveshak.api.db.failed_jobs import record_failed_job

        job_id = f"shape-{uuid.uuid4()}"
        async with db_pool.acquire() as conn:
            await record_failed_job(conn, job_id, "fn", "[]", "boom", "q")
        assert await _typeof(db_pool, "failed_jobs", "labels", job_id, "job_id") == "object"
        async with db_pool.acquire() as conn:
            await conn.execute("DELETE FROM failed_jobs WHERE job_id = $1", job_id)

    async def test_report_row(self, db_pool, make_topic):
        from anveshak.reporter.db import create_report_row

        topic_id = await make_topic(name="JSONB shape report topic")
        report_id = str(uuid.uuid4())
        now = datetime.now(UTC)
        await create_report_row(
            db_pool, report_id, topic_id, "intelligence_brief", now - timedelta(days=1), now, 30.0
        )
        assert await _typeof(db_pool, "reports", "labels", report_id) == "object"
