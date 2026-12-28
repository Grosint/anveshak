"""apply_verdict is the only change of a stored quality verdict (ADR 0011).

Against the real test database, because what it must prove is that a
downgrade leaves nothing derived from the text behind: re-extraction once
marked rows low_quality and left 84,034 extracted entities on them.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import pytest
from anveshak.jobs import ANALYST_QUEUE, JOB_ANALYSE_CONTENT, analyse_content_job_id
from anveshak.quality import QualityVerdict, current_ruleset
from anveshak.quality_db import VerdictChange, apply_verdict

from tests.conftest import TEST_LABELS, insert_content_item

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

RULESET = current_ruleset()
LOW = QualityVerdict(quality="low_quality", gate="unique_ratio", ruleset=RULESET)
GOOD = QualityVerdict(quality="good", gate="passed", ruleset=RULESET)
TEXT = "The coastal guard intercepted a trawler carrying contraband near the harbour mouth."


def _embedding() -> list[float]:
    return [1.0] + [0.0] * 383


async def _analysed_item(db_pool, make_topic, make_source) -> tuple[str, str, str]:
    """An analysed item in a cluster, with entities and a near-duplicate pair."""
    topic_id = await make_topic(name=f"Test Topic verdict {uuid.uuid4().hex[:6]}")
    source_id = await make_source()
    cluster_id = f"cluster-{uuid.uuid4()}"
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO narrative_clusters (id, topic_id, label, item_count, labels) "
            "VALUES ($1, $2, 'c', 2, $3::jsonb)",
            cluster_id,
            topic_id,
            TEST_LABELS,
        )
    item = await insert_content_item(
        db_pool, topic_id, source_id, TEXT, embedding=_embedding(), cluster_id=cluster_id
    )
    other = await insert_content_item(
        db_pool, topic_id, source_id, TEXT + " Again.", embedding=_embedding()
    )
    a, b = sorted([item, other])
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE content_items
            SET translated_text = 'x', translation_model = 'm', topic_relevance_score = 0.9,
                entity_minhash = ARRAY[1, 2]::bigint[], stance = 'neutral', hostility = 0.1
            WHERE id = $1
            """,
            item,
        )
        await conn.execute(
            "INSERT INTO extracted_entities (id, content_item_id, entity_type, entity_text, labels) "
            "VALUES ($1, $2, 'GPE', 'harbour', $3::jsonb)",
            str(uuid.uuid4()),
            item,
            TEST_LABELS,
        )
        await conn.execute(
            "INSERT INTO near_duplicates (content_item_a_id, content_item_b_id, similarity_score) "
            "VALUES ($1, $2, 0.99)",
            a,
            b,
        )
    return item, other, topic_id


async def test_downgrade_clears_everything_derived_from_the_text(db_pool, make_topic, make_source):
    item, _other, _topic = await _analysed_item(db_pool, make_topic, make_source)
    arq = AsyncMock()

    async with db_pool.acquire() as conn:
        result = await apply_verdict(conn, item, LOW, arq_pool=arq)

    assert result.change is VerdictChange.DOWNGRADED
    assert result.enqueued is False
    arq.enqueue_job.assert_not_called()
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM content_items WHERE id = $1", item)
        entities = await conn.fetchval(
            "SELECT COUNT(*) FROM extracted_entities WHERE content_item_id = $1", item
        )
        pairs = await conn.fetchval(
            "SELECT COUNT(*) FROM near_duplicates "
            "WHERE content_item_a_id = $1 OR content_item_b_id = $1",
            item,
        )
    assert (row["content_quality"], row["quality_gate"], row["quality_ruleset"]) == (
        "low_quality",
        "unique_ratio",
        RULESET,
    )
    for column in (
        "embedding",
        "translated_text",
        "translation_model",
        "topic_relevance_score",
        "entity_minhash",
        "stance",
        "hostility",
        "narrative_cluster_id",
    ):
        assert row[column] is None, column
    assert entities == 0
    assert pairs == 0
    # The text itself is kept: an analyst can still open the hidden item.
    assert row["clean_text"] == TEXT


async def test_upgrade_enqueues_analysis(db_pool, make_topic, make_source):
    item, _other, _topic = await _analysed_item(db_pool, make_topic, make_source)
    arq = AsyncMock()
    async with db_pool.acquire() as conn:
        await apply_verdict(conn, item, LOW, arq_pool=arq)
        result = await apply_verdict(conn, item, GOOD, arq_pool=arq)
        row = await conn.fetchrow(
            "SELECT content_quality, quality_gate FROM content_items WHERE id = $1", item
        )

    assert result.change is VerdictChange.UPGRADED
    assert result.enqueued is True
    assert (row["content_quality"], row["quality_gate"]) == ("good", "passed")
    arq.enqueue_job.assert_awaited_once_with(
        JOB_ANALYSE_CONTENT,
        item,
        _job_id=analyse_content_job_id(item),
        _queue_name=ANALYST_QUEUE,
    )


async def test_same_quality_is_restamped_without_side_effects(db_pool, make_topic, make_source):
    item, _other, _topic = await _analysed_item(db_pool, make_topic, make_source)
    arq = AsyncMock()
    stale = QualityVerdict(quality="good", gate="passed", ruleset="0:legacy")
    async with db_pool.acquire() as conn:
        await apply_verdict(conn, item, stale, arq_pool=arq)
        result = await apply_verdict(conn, item, GOOD, arq_pool=arq)
        row = await conn.fetchrow(
            "SELECT quality_ruleset, embedding IS NOT NULL AS embedded, "
            "narrative_cluster_id FROM content_items WHERE id = $1",
            item,
        )

    assert result.change is VerdictChange.RESTAMPED
    assert result.enqueued is False
    arq.enqueue_job.assert_not_called()
    assert row["quality_ruleset"] == RULESET
    assert row["embedded"] is True
    assert row["narrative_cluster_id"] is not None


async def test_good_item_never_analysed_is_enqueued(db_pool, make_topic, make_source):
    """A good row with no embedding was skipped by a rule that no longer rejects it."""
    topic_id = await make_topic(name=f"Test Topic verdict {uuid.uuid4().hex[:6]}")
    source_id = await make_source()
    item = await insert_content_item(db_pool, topic_id, source_id, TEXT)
    arq = AsyncMock()
    async with db_pool.acquire() as conn:
        result = await apply_verdict(conn, item, GOOD, arq_pool=arq)

    assert result.change is VerdictChange.RESTAMPED
    assert result.enqueued is True
    arq.enqueue_job.assert_awaited_once()


async def test_low_to_low_still_clears_legacy_derived_data(db_pool, make_topic, make_source):
    """Rows marked low_quality before ADR 0011 kept their embeddings and entities."""
    item, _other, _topic = await _analysed_item(db_pool, make_topic, make_source)
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE content_items SET content_quality = 'low_quality' WHERE id = $1", item
        )
        result = await apply_verdict(conn, item, LOW, arq_pool=AsyncMock())
        entities = await conn.fetchval(
            "SELECT COUNT(*) FROM extracted_entities WHERE content_item_id = $1", item
        )
        embedded = await conn.fetchval(
            "SELECT embedding IS NOT NULL FROM content_items WHERE id = $1", item
        )

    assert result.change is VerdictChange.RESTAMPED
    assert entities == 0
    assert embedded is False


async def test_missing_row_is_reported(db_pool):
    async with db_pool.acquire() as conn:
        result = await apply_verdict(conn, str(uuid.uuid4()), GOOD, arq_pool=AsyncMock())
    assert result.change is VerdictChange.MISSING
    assert result.enqueued is False


async def test_insert_without_a_verdict_fails(db_pool, make_topic, make_source):
    """No default: a writer that forgets to classify fails at insert."""
    import asyncpg

    topic_id = await make_topic(name=f"Test Topic verdict {uuid.uuid4().hex[:6]}")
    source_id = await make_source()
    async with db_pool.acquire() as conn:
        org_id = await conn.fetchval("SELECT org_id FROM topics WHERE id = $1", topic_id)
        with pytest.raises(asyncpg.NotNullViolationError):
            await conn.execute(
                "INSERT INTO content_items (id, topic_id, source_id, org_id, raw_text, "
                "clean_text, content_hash, labels) VALUES ($1, $2, $3, $4, 't', 't', $5, $6)",
                str(uuid.uuid4()),
                topic_id,
                source_id,
                org_id,
                uuid.uuid4().hex,
                TEST_LABELS,
            )


async def test_quality_outside_the_two_values_is_refused(db_pool, make_topic, make_source):
    import asyncpg

    topic_id = await make_topic(name=f"Test Topic verdict {uuid.uuid4().hex[:6]}")
    source_id = await make_source()
    item = await insert_content_item(db_pool, topic_id, source_id, TEXT)
    async with db_pool.acquire() as conn:
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(
                "UPDATE content_items SET content_quality = 'pending' WHERE id = $1", item
            )


async def test_downgrade_recounts_the_cluster_it_leaves(db_pool, make_topic, make_source):
    """A hidden item must stop counting toward its cluster's signal threshold.

    Two sources in one cluster give an independent source count of 2. Hiding
    one source's item leaves one source, so the count must drop to 1 and the
    item count with it, rather than waiting for the next clustering pass.
    """
    topic_id = await make_topic(name=f"Test Topic verdict {uuid.uuid4().hex[:6]}")
    cluster_id = f"cluster-{uuid.uuid4()}"
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO narrative_clusters (id, topic_id, label, item_count, "
            "independent_source_count, labels) VALUES ($1, $2, 'c', 2, 2, $3::jsonb)",
            cluster_id,
            topic_id,
            TEST_LABELS,
        )
    kept = await insert_content_item(
        db_pool,
        topic_id,
        await make_source(),
        f"{TEXT} {uuid.uuid4()}",
        embedding=_embedding(),
        cluster_id=cluster_id,
    )
    hidden = await insert_content_item(
        db_pool,
        topic_id,
        await make_source(),
        f"{TEXT} {uuid.uuid4()}",
        embedding=[0.0, 1.0] + [0.0] * 382,
        cluster_id=cluster_id,
    )

    async with db_pool.acquire() as conn:
        await apply_verdict(conn, hidden, LOW, arq_pool=AsyncMock())
        cluster = await conn.fetchrow(
            "SELECT item_count, independent_source_count, "
            "embedding_centroid::text AS centroid FROM narrative_clusters WHERE id = $1",
            cluster_id,
        )
        members = await conn.fetchval(
            "SELECT COUNT(*) FROM content_items WHERE narrative_cluster_id = $1", cluster_id
        )

    assert members == 1
    assert (cluster["item_count"], cluster["independent_source_count"]) == (1, 1)
    # The centroid is the remaining member's unit vector, not the mean of both.
    assert cluster["centroid"].startswith("[1,0,")
    assert kept


async def test_downgrade_keeps_counting_a_near_duplicate_rule(db_pool, make_topic, make_source):
    """The recount leaves out a republished copy, as the clustering pass does."""
    topic_id = await make_topic(name=f"Test Topic verdict {uuid.uuid4().hex[:6]}")
    cluster_id = f"cluster-{uuid.uuid4()}"
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO narrative_clusters (id, topic_id, label, item_count, "
            "independent_source_count, labels) VALUES ($1, $2, 'c', 3, 3, $3::jsonb)",
            cluster_id,
            topic_id,
            TEST_LABELS,
        )
    ids = [
        await insert_content_item(
            db_pool,
            topic_id,
            await make_source(),
            f"{TEXT} {uuid.uuid4()}",
            embedding=_embedding(),
            cluster_id=cluster_id,
        )
        for _ in range(3)
    ]
    original, copy, hidden = ids
    a, b = sorted([original, copy])
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO near_duplicates (content_item_a_id, content_item_b_id, similarity_score) "
            "VALUES ($1, $2, 0.99)",
            a,
            b,
        )
        await apply_verdict(conn, hidden, LOW, arq_pool=AsyncMock())
        isc = await conn.fetchval(
            "SELECT independent_source_count FROM narrative_clusters WHERE id = $1", cluster_id
        )

    # Two members left, one a copy of the other: one independent source.
    assert isc == 1
