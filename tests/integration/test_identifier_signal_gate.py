"""An identifier signal is built from in-scope content and fires once per new source.

The local real-data run fired identifier_convergence signals on X handles such
as narendramodi, each quoted by two outlets in articles the topic scored 0.10 to
0.28 for relevance, and fired them again the next day on the same evidence.

Two causes, both pinned here against the real schema:

  1. The identifier input read every entity of the topic, with no quality or
     relevance gate, against rule 13 and every-consumer gating, and skipped
     items backfill linked in.
  2. The identifier signal throttled to once per 24h, but never asked whether
     an earlier signal had already reported the same source count (#73).

Requires: make up (anveshak_test DB migrated).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest
from anveshak.quality import QualityVerdict, current_ruleset
from anveshak.quality_db import apply_verdict

from tests.conftest import TEST_LABELS, TEST_ORG_ID, insert_content_item

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

HANDLE = "narendramodi"
EMBEDDING = [1.0] + [0.0] * 383
RELEVANT = 0.80
OFF_TOPIC = 0.10

LOW = QualityVerdict(quality="low_quality", gate="unique_ratio", ruleset=current_ruleset())

SQL_INSERT_ENTITY = """
    INSERT INTO extracted_entities
        (id, content_item_id, entity_type, entity_text, confidence, language, created_at, labels)
    VALUES ($1, $2, 'X_HANDLE', $3, 0.95, 'en', $4, $5)
"""

SQL_SET_RELEVANCE = "UPDATE content_items SET topic_relevance_score = $2 WHERE id = $1"

SQL_SET_TOPIC_STATUS = "UPDATE topics SET status = $2 WHERE id = $1"

SQL_BACKFILL = """
    INSERT INTO topic_content_items (topic_id, content_item_id, similarity_score, assigned_at)
    VALUES ($1, $2, 0.9, $3)
"""

SQL_CLUSTER = """
    SELECT id, source_count, content_item_count
    FROM identifier_clusters
    WHERE topic_id = $1 AND identifier_type = 'X_HANDLE' AND identifier_value = $2
"""

SQL_CLUSTER_ITEMS = """
    SELECT content_item_id FROM identifier_cluster_items WHERE identifier_cluster_id = $1
"""

SQL_SIGNAL_COUNT = """
    SELECT COUNT(*) FROM signals
    WHERE topic_id = $1 AND signal_type = 'identifier_convergence'
"""

# Moves every earlier signal of the topic out of the 24h throttle window, as the
# next day's check would see them.
SQL_AGE_SIGNALS = """
    UPDATE signals SET created_at = created_at - INTERVAL '25 hours',
                       updated_at = updated_at - INTERVAL '25 hours'
    WHERE topic_id = $1 AND signal_type = 'identifier_convergence'
"""


SQL_INSERT_SIGNAL = """
    INSERT INTO signals (id, topic_id, signal_type, description, evidence,
                         status, created_at, updated_at, labels)
    VALUES ($1, $2, 'identifier_convergence', 'x', $3, 'new', $4, $4, $5)
"""

SQL_SIGNAL_CREATED_AT = "SELECT created_at FROM signals WHERE topic_id = $1"

OTHER_ORG_ID = "org-identifier-gate-other"

SQL_ENSURE_OTHER_ORG = """
    INSERT INTO organizations (id, name, slug, created_at, updated_at, labels)
    VALUES ($1, 'Identifier gate other org', 'identifier-gate-other', NOW(), NOW(), $2)
    ON CONFLICT (id) DO NOTHING
"""


async def _noop_broadcast(payload: dict) -> None:
    pass


async def _item_with_handle(
    db_pool: asyncpg.Pool,
    topic_id: str,
    source_id: str,
    relevance: float,
    org_id: str = TEST_ORG_ID,
) -> str:
    item_id = await insert_content_item(
        db_pool,
        topic_id,
        source_id,
        f"Statement posted by @{HANDLE} today {uuid.uuid4()}",
        embedding=EMBEDDING,
        org_id=org_id,
    )
    async with db_pool.acquire() as conn:
        await conn.execute(SQL_SET_RELEVANCE, item_id, relevance)
        await conn.execute(
            SQL_INSERT_ENTITY, str(uuid.uuid4()), item_id, HANDLE, datetime.now(UTC), TEST_LABELS
        )
    return item_id


async def _cycle_and_check(db_pool: asyncpg.Pool) -> None:
    from anveshak.analyst.identifier_signals import check_identifier_signals
    from anveshak.analyst.scheduler import _run_identifier_cluster_cycle

    await _run_identifier_cluster_cycle(db_pool)
    await check_identifier_signals(db_pool, _noop_broadcast)


async def _signal_count(db_pool: asyncpg.Pool, topic_id: str) -> int:
    async with db_pool.acquire() as conn:
        return await conn.fetchval(SQL_SIGNAL_COUNT, topic_id)


async def test_off_topic_items_build_no_cluster_and_no_signal(db_pool, make_topic, make_source):
    topic_id = await make_topic(name="Off-topic identifier topic")
    for n in range(2):
        await _item_with_handle(db_pool, topic_id, await make_source(name=f"Outlet {n}"), OFF_TOPIC)

    await _cycle_and_check(db_pool)

    async with db_pool.acquire() as conn:
        assert await conn.fetchrow(SQL_CLUSTER, topic_id, HANDLE) is None
    assert await _signal_count(db_pool, topic_id) == 0


async def test_fires_once_then_again_only_on_a_new_source(db_pool, make_topic, make_source):
    topic_id = await make_topic(name="Relevant identifier topic")
    sources = [await make_source(name=f"Relevant outlet {n}") for n in range(3)]
    await _item_with_handle(db_pool, topic_id, sources[0], RELEVANT)
    await _item_with_handle(db_pool, topic_id, sources[1], RELEVANT)

    await _cycle_and_check(db_pool)
    assert await _signal_count(db_pool, topic_id) == 1

    # The next day, nothing new: the same two sources are no new confirmation.
    async with db_pool.acquire() as conn:
        await conn.execute(SQL_AGE_SIGNALS, topic_id)
    await _cycle_and_check(db_pool)
    assert await _signal_count(db_pool, topic_id) == 1

    # A third source confirms it: that is news.
    await _item_with_handle(db_pool, topic_id, sources[2], RELEVANT)
    await _cycle_and_check(db_pool)
    assert await _signal_count(db_pool, topic_id) == 2


async def test_backfilled_items_cluster_under_the_topic_they_were_linked_into(
    db_pool, make_topic, make_source
):
    collector = await make_topic(name="Collecting topic")
    linked = await make_topic(name="Backfilled topic")
    async with db_pool.acquire() as conn:
        # Only the linked topic is read, so a cluster can come only from backfill.
        await conn.execute(SQL_SET_TOPIC_STATUS, collector, "paused")

    items = [
        await _item_with_handle(
            db_pool, collector, await make_source(name=f"Backfill outlet {n}"), RELEVANT
        )
        for n in range(2)
    ]
    async with db_pool.acquire() as conn:
        for item_id in items:
            await conn.execute(SQL_BACKFILL, linked, item_id, datetime.now(UTC))

    from anveshak.analyst.scheduler import _run_identifier_cluster_cycle

    await _run_identifier_cluster_cycle(db_pool)

    async with db_pool.acquire() as conn:
        cluster = await conn.fetchrow(SQL_CLUSTER, linked, HANDLE)
        assert cluster is not None, "backfilled items were not read"
        members = {r["content_item_id"] for r in await conn.fetch(SQL_CLUSTER_ITEMS, cluster["id"])}
        assert members == set(items)
        assert await conn.fetchrow(SQL_CLUSTER, collector, HANDLE) is None


async def test_another_organisations_backfilled_item_is_never_read(
    db_pool, make_topic, make_source
):
    """Backfill links by embedding alone, across organisations; the identifier input must not."""
    async with db_pool.acquire() as conn:
        await conn.execute(SQL_ENSURE_OTHER_ORG, OTHER_ORG_ID, TEST_LABELS)
    collector = await make_topic(name="Other org collecting topic", org_id=OTHER_ORG_ID)
    linked = await make_topic(name="Own org topic")
    async with db_pool.acquire() as conn:
        await conn.execute(SQL_SET_TOPIC_STATUS, collector, "paused")

    items = [
        await _item_with_handle(
            db_pool,
            collector,
            await make_source(name=f"Other org outlet {n}"),
            RELEVANT,
            org_id=OTHER_ORG_ID,
        )
        for n in range(2)
    ]
    async with db_pool.acquire() as conn:
        for item_id in items:
            await conn.execute(SQL_BACKFILL, linked, item_id, datetime.now(UTC))

    await _cycle_and_check(db_pool)

    async with db_pool.acquire() as conn:
        assert await conn.fetchrow(SQL_CLUSTER, linked, HANDLE) is None
    assert await _signal_count(db_pool, linked) == 0


async def test_an_item_downgraded_after_clustering_stops_counting(db_pool, make_topic, make_source):
    topic_id = await make_topic(name="Downgraded identifier topic")
    first = await _item_with_handle(db_pool, topic_id, await make_source(name="Outlet A"), RELEVANT)
    await _item_with_handle(db_pool, topic_id, await make_source(name="Outlet B"), RELEVANT)

    from anveshak.analyst.identifier_signals import check_identifier_signals
    from anveshak.analyst.scheduler import _run_identifier_cluster_cycle

    await _run_identifier_cluster_cycle(db_pool)
    async with db_pool.acquire() as conn:
        cluster = await conn.fetchrow(SQL_CLUSTER, topic_id, HANDLE)
    assert cluster["source_count"] == 2

    async with db_pool.acquire() as conn:
        await apply_verdict(conn, first, LOW, arq_pool=None)

    await check_identifier_signals(db_pool, _noop_broadcast)

    async with db_pool.acquire() as conn:
        after = await conn.fetchrow(SQL_CLUSTER, topic_id, HANDLE)
        kept = await conn.fetch(SQL_CLUSTER_ITEMS, cluster["id"])
    assert (after["id"], after["source_count"], after["content_item_count"]) == (
        cluster["id"],
        1,
        1,
    )
    # The row stays, so the item counts again if it is ever upgraded.
    assert len(kept) == 2
    assert await _signal_count(db_pool, topic_id) == 0


async def test_aged_signal_fixture_moves_out_of_the_window(db_pool, make_topic):
    """Guards the 25h fixture: aged signals must fall outside the 24h throttle."""
    topic_id = await make_topic(name="Aging fixture topic")
    now = datetime.now(UTC)
    async with db_pool.acquire() as conn:
        await conn.execute(
            SQL_INSERT_SIGNAL,
            str(uuid.uuid4()),
            topic_id,
            {"identifier_cluster_id": "fixture"},
            now,
            TEST_LABELS,
        )
        await conn.execute(SQL_AGE_SIGNALS, topic_id)
        created = await conn.fetchval(SQL_SIGNAL_CREATED_AT, topic_id)
    assert created < now - timedelta(hours=24)
