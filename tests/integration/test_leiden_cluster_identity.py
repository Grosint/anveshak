"""Two Leiden passes on one topic never write to the same cluster row.

A cluster ID was derived from the community index inside one Leiden pass, and
that index restarts at 0 on every pass. A second story on a topic therefore
upserted into the first story's row: it overwrote item_count, centroid and
independent_source_count while the first story's members stayed linked.
The upsert also left archived_at alone, so a cluster that formed into an
archived row stayed invisible to the signal engine.

Found live: a cluster stored item_count 2 with 7 linked members, and another
met its topic's threshold but was archived, so no signal fired.

Requires: Docker Compose (PostgreSQL). Run: make test-integration
"""

from __future__ import annotations

import uuid

import asyncpg
import numpy as np
import pytest
from anveshak.analyst.clustering import cluster_id_for_members, run_clustering
from anveshak.analyst.signal_engine import check_signals

from tests.conftest import LABELS_JSON, insert_content_item

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

SQL_TOPIC_CLUSTERS_WITH_MEMBERS = """
    SELECT nc.id, nc.item_count, nc.independent_source_count,
           nc.embedding_centroid::text AS centroid, nc.archived_at,
           ARRAY(SELECT ci.id FROM content_items ci
                 WHERE ci.narrative_cluster_id = nc.id) AS members
    FROM narrative_clusters nc
    WHERE nc.topic_id = $1
"""

SQL_TOPIC_CONVERGENCE_SIGNALS = """
    SELECT cluster_id FROM signals
    WHERE topic_id = $1 AND signal_type = 'multi_source_convergence'
"""

SQL_INSERT_ARCHIVED_CLUSTER = """
    INSERT INTO narrative_clusters (
        id, topic_id, label, item_count, independent_source_count,
        created_at, updated_at, archived_at, labels
    )
    VALUES ($1, $2, 'archived story', 2, 2, NOW(), NOW(), NOW(), $3::jsonb)
"""


def _story_embeddings(seed: int, count: int) -> list[list[float]]:
    """L2-normalised embeddings tight around one seeded base vector (noise 0.02)."""
    rng = np.random.default_rng(seed)
    base = rng.normal(size=384)
    base /= np.linalg.norm(base)
    vectors = []
    for _ in range(count):
        vector = base + rng.normal(scale=0.02, size=384)
        vectors.append((vector / np.linalg.norm(vector)).tolist())
    return vectors


async def _insert_story(
    db_pool: asyncpg.Pool, topic_id: str, source_ids: list[str], seed: int
) -> set[str]:
    """Insert one story: one item per source id, all near one base vector."""
    ids = set()
    for source_id, embedding in zip(
        source_ids, _story_embeddings(seed, len(source_ids)), strict=True
    ):
        ids.add(
            await insert_content_item(
                db_pool,
                topic_id,
                source_id,
                f"leiden identity story {seed} {uuid.uuid4()}",
                embedding=embedding,
            )
        )
    return ids


async def _clusters(db_pool: asyncpg.Pool, topic_id: str) -> dict[str, dict]:
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(SQL_TOPIC_CLUSTERS_WITH_MEMBERS, topic_id)
    return {r["id"]: {**dict(r), "members": set(r["members"])} for r in rows}


async def test_a_second_story_forms_its_own_cluster_and_leaves_the_first_intact(
    db_pool: asyncpg.Pool, make_topic, make_source
) -> None:
    topic_id = await make_topic(name="Integration Test Topic leiden identity two passes")
    one_source = await make_source(name="Test Source leiden identity first")
    first_story = await _insert_story(db_pool, topic_id, [one_source, one_source], seed=811)

    await run_clustering(topic_id, db_pool)
    after_first_pass = await _clusters(db_pool, topic_id)
    assert len(after_first_pass) == 1
    first_id, first_row = next(iter(after_first_pass.items()))
    assert first_row["members"] == first_story
    assert first_row["item_count"] == 2

    other_sources = [await make_source(name=f"Test Source leiden identity {n}") for n in range(3)]
    second_story = await _insert_story(db_pool, topic_id, other_sources, seed=812)

    await run_clustering(topic_id, db_pool)
    after_second_pass = await _clusters(db_pool, topic_id)

    assert len(after_second_pass) == 2
    assert after_second_pass[first_id] == first_row
    (second_row,) = [row for cid, row in after_second_pass.items() if cid != first_id]
    assert second_row["members"] == second_story
    assert second_row["item_count"] == 3
    assert second_row["independent_source_count"] == 3


async def test_a_signal_fires_on_a_second_pass_cluster_that_meets_the_threshold(
    db_pool: asyncpg.Pool, make_topic, make_source
) -> None:
    topic_id = await make_topic(
        name="Integration Test Topic leiden identity signal", signal_threshold=2
    )
    one_source = await make_source(name="Test Source leiden identity quiet")
    await _insert_story(db_pool, topic_id, [one_source, one_source], seed=821)
    await run_clustering(topic_id, db_pool)

    loud_sources = [
        await make_source(name=f"Test Source leiden identity loud {n}") for n in range(2)
    ]
    second_story = await _insert_story(db_pool, topic_id, loud_sources, seed=822)
    await run_clustering(topic_id, db_pool)

    async def _ignore(_payload: dict) -> None:
        return None

    await check_signals(db_pool, _ignore)

    async with db_pool.acquire() as conn:
        signalled = await conn.fetch(SQL_TOPIC_CONVERGENCE_SIGNALS, topic_id)
    clusters = await _clusters(db_pool, topic_id)
    assert [clusters[r["cluster_id"]]["members"] for r in signalled] == [second_story]


async def test_a_cluster_that_forms_into_an_archived_row_is_live(
    db_pool: asyncpg.Pool, make_topic, make_source
) -> None:
    topic_id = await make_topic(name="Integration Test Topic leiden identity archived")
    sources = [
        await make_source(name=f"Test Source leiden identity archived {n}") for n in range(2)
    ]
    story = await _insert_story(db_pool, topic_id, sources, seed=831)

    # The same members formed this cluster once, were archived, and have been
    # unlinked so they form it again, as a replay or a repair does.
    cluster_id = cluster_id_for_members(topic_id, sorted(story))
    async with db_pool.acquire() as conn:
        await conn.execute(SQL_INSERT_ARCHIVED_CLUSTER, cluster_id, topic_id, LABELS_JSON)

    await run_clustering(topic_id, db_pool)

    clusters = await _clusters(db_pool, topic_id)
    assert set(clusters) == {cluster_id}
    assert clusters[cluster_id]["members"] == story
    assert clusters[cluster_id]["archived_at"] is None
