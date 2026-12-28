"""A cluster's independent source count does not depend on how it last grew.

A full Leiden pass counts sources after dropping the 'b' side of every
near-duplicate pair inside the cluster. Incremental assignment of new items
to an existing cluster recounted every source with no such exclusion, so a
copy republished by a second outlet inflated the stored count the signal
engine fires on.

Found on the Youth Grievance Topic: stored counts of 10 and 7 where the
near-duplicate rule gives 8 and 5.

Requires: Docker Compose (PostgreSQL). Run: make test-integration
"""

from __future__ import annotations

import hashlib
import uuid

import numpy as np
import pytest

from tests.conftest import TEST_ORG_ID

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

TEST_LABELS = {"classification": "OPEN", "domain": "osint", "owner_org": "anveshak"}


def _unit_vector(seed: int) -> np.ndarray:
    vector = np.random.default_rng(seed).normal(size=384)
    return (vector / np.linalg.norm(vector)).astype(np.float32)


async def _item(conn, topic_id: str, source_id: str, item_id: str, cluster_id: str | None):
    text = f"incremental isc {item_id}"
    await conn.execute(
        """
        INSERT INTO content_items (
            id, topic_id, source_id, narrative_cluster_id, org_id,
            raw_text, clean_text, content_hash, captured_at, labels, content_quality, quality_gate, quality_ruleset
        )
        VALUES ($1, $2, $3, $4, $5, $6, $6, $7, NOW(), $8::jsonb, 'good', 'passed', 'test:fixture')
        """,
        item_id,
        topic_id,
        source_id,
        cluster_id,
        TEST_ORG_ID,
        text,
        hashlib.sha256(text.encode()).hexdigest(),
        TEST_LABELS,
    )


async def test_a_near_duplicate_assigned_incrementally_does_not_inflate_the_count(
    db_pool, make_topic, make_source
):
    from anveshak.analyst.clustering import EmbeddingRow, update_cluster_with_assignments

    topic_id = await make_topic(name="Integration Test Topic incremental isc")
    first_source = await make_source(name="Test Source incremental original")
    second_source = await make_source(name="Test Source incremental copy")

    # Pairs are stored with the lexically smaller id on the 'a' side, which
    # stays canonical. The copy gets the larger id, so it is the 'b' side.
    original, copy = "00000000-isc-original-" + uuid.uuid4().hex, "ffffffff-isc-copy"
    copy += uuid.uuid4().hex
    cluster_id = str(uuid.uuid4())
    centroid = _unit_vector(1)

    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO narrative_clusters (
                id, topic_id, label, item_count, independent_source_count,
                embedding_centroid, created_at, updated_at, labels
            )
            VALUES ($1, $2, 'incremental', 1, 1, $3::vector, NOW(), NOW(), $4::jsonb)
            """,
            cluster_id,
            topic_id,
            "[" + ",".join(f"{x:.8f}" for x in centroid) + "]",
            TEST_LABELS,
        )
        await _item(conn, topic_id, first_source, original, cluster_id)
        await _item(conn, topic_id, second_source, copy, None)
        await conn.execute(
            "INSERT INTO near_duplicates (content_item_a_id, content_item_b_id, "
            "similarity_score) VALUES ($1, $2, 0.97)",
            original,
            copy,
        )

    isc = await update_cluster_with_assignments(
        db_pool,
        cluster_id,
        [EmbeddingRow(copy, centroid, second_source, None)],
        centroid,
        existing_item_count=1,
    )

    async with db_pool.acquire() as conn:
        stored = await conn.fetchval(
            "SELECT independent_source_count FROM narrative_clusters WHERE id = $1", cluster_id
        )
    assert isc == 1
    assert stored == 1


async def test_an_independent_source_assigned_incrementally_still_counts(
    db_pool, make_topic, make_source
):
    from anveshak.analyst.clustering import EmbeddingRow, update_cluster_with_assignments

    topic_id = await make_topic(name="Integration Test Topic incremental isc independent")
    first_source = await make_source(name="Test Source incremental first")
    second_source = await make_source(name="Test Source incremental second")
    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    cluster_id = str(uuid.uuid4())
    centroid = _unit_vector(2)

    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO narrative_clusters (
                id, topic_id, label, item_count, independent_source_count,
                embedding_centroid, created_at, updated_at, labels
            )
            VALUES ($1, $2, 'incremental', 1, 1, $3::vector, NOW(), NOW(), $4::jsonb)
            """,
            cluster_id,
            topic_id,
            "[" + ",".join(f"{x:.8f}" for x in centroid) + "]",
            TEST_LABELS,
        )
        await _item(conn, topic_id, first_source, first, cluster_id)
        await _item(conn, topic_id, second_source, second, None)

    isc = await update_cluster_with_assignments(
        db_pool,
        cluster_id,
        [EmbeddingRow(second, centroid, second_source, None)],
        centroid,
        existing_item_count=1,
    )

    assert isc == 2
