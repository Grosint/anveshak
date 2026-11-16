"""A detector fires again on a cluster only when its evidence is new - issue #73.

The 24 hour dedup window alone let every detector re-fire on unchanged
evidence once a day, and once per stage in a Replay, so the Situation
timeline showed one confirmation as several. Each test runs a detector twice
on the same cluster, more than 24 hours apart, and asserts the second pass
fires only when the evidence has changed.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from tests.conftest import TEST_ORG_ID

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

LABELS = '{"classification":"OPEN","domain":"osint","owner_org":"anveshak"}'

CALL = (
    "All are invited to join the gathering outside the collectorate. "
    "Everyone gather at Town Square tomorrow at 4pm."
)

# Two passes 48 hours apart: past the 24 hour window, inside the
# mobilisation content window. A reference time cannot be in the future.
FIRST_PASS = timedelta(days=3)
SECOND_PASS = timedelta(days=1)


@pytest.fixture(autouse=True)
def clock_on(monkeypatch):
    """The second pass runs at a later reference time, which only a Replay
    environment permits."""
    monkeypatch.setenv("VIRTUAL_CLOCK_ENABLED", "true")
    monkeypatch.setenv("ENVIRONMENT", "test")


@pytest.fixture
async def topic(db_pool, make_topic):
    topic_id = await make_topic(name="Integration Test Topic signal refire")
    yield topic_id
    async with db_pool.acquire() as conn:
        await conn.execute("DELETE FROM signals WHERE topic_id = $1", topic_id)
        await conn.execute("DELETE FROM content_items WHERE topic_id = $1", topic_id)
        await conn.execute("DELETE FROM narrative_clusters WHERE topic_id = $1", topic_id)


async def _cluster(db_pool, topic_id: str, independent_source_count: int) -> str:
    cluster_id = str(uuid.uuid4())
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO narrative_clusters (
                id, topic_id, label, item_count, independent_source_count,
                created_at, updated_at, labels
            )
            VALUES ($1, $2, 'Refire test cluster', 0, $3, NOW(), NOW(), $4::jsonb)
            """,
            cluster_id,
            topic_id,
            independent_source_count,
            LABELS,
        )
    return cluster_id


async def _item(
    db_pool, topic_id: str, source_id: str, cluster_id: str, text: str, age_days: int = 4
) -> str:
    item_id = str(uuid.uuid4())
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO content_items (
                id, topic_id, source_id, narrative_cluster_id, org_id,
                raw_text, clean_text, language, content_hash, captured_at, labels, content_quality, quality_gate, quality_ruleset
            )
            VALUES ($1, $2, $3, $4, $5, $6, $6, 'en', $1,
                    NOW() - make_interval(days => $8), $7::jsonb, 'good', 'passed', 'test:fixture')
            """,
            item_id,
            topic_id,
            source_id,
            cluster_id,
            TEST_ORG_ID,
            text,
            LABELS,
            age_days,
        )
    return item_id


async def _evidence(db_pool, cluster_id: str, signal_type: str) -> list[dict]:
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT evidence FROM signals WHERE cluster_id = $1 AND signal_type = $2 "
            "ORDER BY created_at",
            cluster_id,
            signal_type,
        )
    return [
        r["evidence"] if isinstance(r["evidence"], dict) else json.loads(r["evidence"])
        for r in rows
    ]


async def _noop(_payload) -> None:
    """Broadcast stub."""


class TestConvergence:
    async def test_an_unchanged_source_count_does_not_refire(self, db_pool, topic):
        from anveshak.analyst.signal_engine import check_signals

        cluster_id = await _cluster(db_pool, topic, independent_source_count=3)
        now = datetime.now(UTC)

        await check_signals(db_pool, _noop, reference_time=now - FIRST_PASS)
        await check_signals(db_pool, _noop, reference_time=now - SECOND_PASS)

        assert len(await _evidence(db_pool, cluster_id, "multi_source_convergence")) == 1

    async def test_a_new_independent_source_fires_again(self, db_pool, topic):
        from anveshak.analyst.signal_engine import check_signals

        cluster_id = await _cluster(db_pool, topic, independent_source_count=3)
        now = datetime.now(UTC)

        await check_signals(db_pool, _noop, reference_time=now - FIRST_PASS)
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE narrative_clusters SET independent_source_count = 4 WHERE id = $1",
                cluster_id,
            )
        await check_signals(db_pool, _noop, reference_time=now - SECOND_PASS)

        counts = [
            e["independent_source_count"]
            for e in await _evidence(db_pool, cluster_id, "multi_source_convergence")
        ]
        assert counts == [3, 4]

    async def test_a_lower_source_count_does_not_refire(self, db_pool, topic):
        from anveshak.analyst.signal_engine import check_signals

        cluster_id = await _cluster(db_pool, topic, independent_source_count=4)
        now = datetime.now(UTC)

        await check_signals(db_pool, _noop, reference_time=now - FIRST_PASS)
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE narrative_clusters SET independent_source_count = 3 WHERE id = $1",
                cluster_id,
            )
        await check_signals(db_pool, _noop, reference_time=now - SECOND_PASS)

        assert len(await _evidence(db_pool, cluster_id, "multi_source_convergence")) == 1


class TestMobilization:
    async def test_the_same_items_do_not_refire(self, db_pool, topic, make_source):
        from anveshak.analyst.mobilization import check_mobilization_calls

        source = await make_source(name="Test Source refire same")
        cluster_id = await _cluster(db_pool, topic, independent_source_count=1)
        await _item(db_pool, topic, source, cluster_id, CALL)
        await _item(db_pool, topic, source, cluster_id, CALL + " Again.")
        now = datetime.now(UTC)

        await check_mobilization_calls(db_pool, _noop, reference_time=now - FIRST_PASS)
        await check_mobilization_calls(db_pool, _noop, reference_time=now - SECOND_PASS)

        assert len(await _evidence(db_pool, cluster_id, "mobilization_call")) == 1

    async def test_a_new_item_stating_the_call_fires_again(self, db_pool, topic, make_source):
        from anveshak.analyst.mobilization import check_mobilization_calls

        source = await make_source(name="Test Source refire new")
        cluster_id = await _cluster(db_pool, topic, independent_source_count=1)
        await _item(db_pool, topic, source, cluster_id, CALL)
        await _item(db_pool, topic, source, cluster_id, CALL + " Again.")
        now = datetime.now(UTC)

        await check_mobilization_calls(db_pool, _noop, reference_time=now - FIRST_PASS)
        await _item(db_pool, topic, source, cluster_id, CALL + " Once more.", age_days=2)
        await check_mobilization_calls(db_pool, _noop, reference_time=now - SECOND_PASS)

        evidence = await _evidence(db_pool, cluster_id, "mobilization_call")
        item_sets = [frozenset(e["content_item_ids"]) for e in evidence]
        assert len(item_sets) == 2
        assert item_sets[0] != item_sets[1]
