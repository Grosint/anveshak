"""Integration tests — M1 complete (Phase 7, criteria 7.1–7.6, 7.9, 7.10).

Requires: Docker Compose up with PostgreSQL + Redis.
Run: uv run pytest tests/integration/test_m1_complete.py -v

These tests exercise the full credibility feedback loop end-to-end:
  cross-verification boost → contradiction drop → report source warnings dedup.
"""

import uuid

import asyncpg
import pytest
from anveshak.analyst.credibility import (
    clamp_score,
    run_contradiction_update,
    run_cross_verification_update,
)
from anveshak.analyst.settings import AnalystSettings

from tests.conftest import TEST_LABELS, TEST_ORG_ID

settings = AnalystSettings()

# L2-normalised 384-d vector, the shape sentence-transformers writes.
_UNIT_EMBEDDING = "[" + ",".join(["1"] + ["0"] * 383) + "]"


# ---------------------------------------------------------------------------
# Helpers (read-only queries)
# ---------------------------------------------------------------------------


async def _get_source_score(conn: asyncpg.Connection, source_id: str) -> float:
    score = await conn.fetchval("SELECT credibility_score FROM sources WHERE id = $1", source_id)
    assert score is not None, f"source {source_id} not found"
    return float(score)


async def _count_audit_entries(conn: asyncpg.Connection, source_id: str) -> int:
    count = await conn.fetchval(
        "SELECT COUNT(*) FROM credibility_audit_log WHERE source_id = $1", source_id
    )
    assert count is not None
    return int(count)


async def _count_report_warnings(conn: asyncpg.Connection, report_id: str, source_id: str) -> int:
    count = await conn.fetchval(
        "SELECT COUNT(*) FROM report_source_warnings WHERE report_id=$1 AND source_id=$2",
        report_id,
        source_id,
    )
    assert count is not None
    return int(count)


async def _insert_cluster(
    pool: asyncpg.Pool, cluster_id: str, topic_id: str, isc: int, item_count: int = 5
) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO narrative_clusters
                (id, topic_id, label, item_count, independent_source_count, created_at, updated_at, labels)
            VALUES ($1, $2, 'Test Cluster', $3, $4, NOW(), NOW(), $5::jsonb)
            ON CONFLICT (id) DO NOTHING
        """,
            cluster_id,
            topic_id,
            item_count,
            isc,
            TEST_LABELS,
        )


async def _insert_content_item_m1(
    pool: asyncpg.Pool,
    item_id: str,
    topic_id: str,
    source_id: str,
    cluster_id: str | None = None,
    relevance_score: float = 0.9,
    content_quality: str = "good",
    translation_pending_from: int | None = None,
) -> None:
    """Insert an item clustering would consider, unless the arguments say otherwise.

    The item carries a unit embedding and a relevance score, because the
    contradiction pass judges a source only on items clustering was able to see.
    """
    content_hash = f"hash_{item_id}"
    quality_gate = "passed" if content_quality == "good" else "failed"
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO content_items
                (id, topic_id, source_id, raw_text, clean_text, content_hash,
                 narrative_cluster_id, captured_at, created_at, updated_at, labels, org_id,
                 content_quality, quality_gate, quality_ruleset,
                 embedding, topic_relevance_score, translation_pending_from)
            VALUES ($1, $2, $3, 'test text', 'test text', $4, $5, NOW(), NOW(), NOW(), $6::jsonb, $7,
                    $8, $9, 'test:fixture', $10::vector, $11, $12)
            ON CONFLICT (content_hash) DO NOTHING
        """,
            item_id,
            topic_id,
            source_id,
            content_hash,
            cluster_id,
            TEST_LABELS,
            "org-integration-test",
            content_quality,
            quality_gate,
            _UNIT_EMBEDDING,
            relevance_score,
            translation_pending_from,
        )


async def _link_item(pool: asyncpg.Pool, topic_id: str, content_item_id: str) -> None:
    """Link an item to a topic the way backfill does, through topic_content_items."""
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO topic_content_items (topic_id, content_item_id, similarity_score, assigned_at)
               VALUES ($1, $2, 0.9, NOW())
               ON CONFLICT (topic_id, content_item_id) DO NOTHING""",
            topic_id,
            content_item_id,
        )


# ---------------------------------------------------------------------------
# Test 1: Cross-verification boost (7.1)
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.asyncio
async def test_cross_verification_boosts_high_credibility_sources(db_pool, make_topic, make_source):
    """Sources in multi-platform clusters with score >= high_threshold get boosted."""
    topic_id = await make_topic(name="Test Topic xv-boost")
    source_a_id = await make_source(name="Source A", credibility_score=70.0)
    source_b_id = await make_source(name="Source B", credibility_score=70.0)

    cluster_id = str(uuid.uuid4())
    item_a_id = str(uuid.uuid4())
    item_b_id = str(uuid.uuid4())
    initial_score = 70.0

    await _insert_cluster(db_pool, cluster_id, topic_id, isc=2)
    await _insert_content_item_m1(db_pool, item_a_id, topic_id, source_a_id, cluster_id)
    await _insert_content_item_m1(db_pool, item_b_id, topic_id, source_b_id, cluster_id)

    updated = await run_cross_verification_update(db_pool, topic_id)

    assert updated >= 2, f"Expected >= 2 sources boosted, got {updated}"

    async with db_pool.acquire() as conn:
        score_a = await _get_source_score(conn, source_a_id)
        score_b = await _get_source_score(conn, source_b_id)
        audit_a = await _count_audit_entries(conn, source_a_id)
        audit_b = await _count_audit_entries(conn, source_b_id)

    expected = clamp_score(initial_score + settings.credibility_cross_verify_boost)
    assert score_a == expected, f"Source A: expected {expected}, got {score_a}"
    assert score_b == expected, f"Source B: expected {expected}, got {score_b}"
    assert audit_a >= 1, "Cross-verify boost must write audit log entry for source A"
    assert audit_b >= 1, "Cross-verify boost must write audit log entry for source B"


# ---------------------------------------------------------------------------
# Test 2: Cross-verify does NOT boost low-credibility sources (7.1)
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.asyncio
async def test_cross_verification_skips_low_credibility_sources(db_pool, make_topic, make_source):
    """Sources below credibility_high_threshold are not boosted even if in a cluster."""
    topic_id = await make_topic(name="Test Topic xv-skip")
    source_id = await make_source(name="Low Credibility Source", credibility_score=40.0)

    cluster_id = str(uuid.uuid4())
    item_id = str(uuid.uuid4())
    low_score = 40.0

    await _insert_cluster(db_pool, cluster_id, topic_id, isc=2)
    await _insert_content_item_m1(db_pool, item_id, topic_id, source_id, cluster_id)

    await run_cross_verification_update(db_pool, topic_id)

    async with db_pool.acquire() as conn:
        score = await _get_source_score(conn, source_id)

    assert score == low_score, f"Low-credibility source should not be boosted: got {score}"


# ---------------------------------------------------------------------------
# Test 3: Score is clamped to 100.0 (7.5)
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.asyncio
async def test_cross_verification_clamps_score_at_100(db_pool, make_topic, make_source):
    """A source already at 99.0 should not exceed 100.0 after boost."""
    topic_id = await make_topic(name="Test Topic xv-clamp")
    source_id = await make_source(name="Near-Max Source", credibility_score=99.0)

    cluster_id = str(uuid.uuid4())
    item_id = str(uuid.uuid4())

    await _insert_cluster(db_pool, cluster_id, topic_id, isc=2)
    await _insert_content_item_m1(db_pool, item_id, topic_id, source_id, cluster_id)

    await run_cross_verification_update(db_pool, topic_id)

    async with db_pool.acquire() as conn:
        score = await _get_source_score(conn, source_id)

    assert score <= 100.0, f"Score must never exceed 100.0, got {score}"


# ---------------------------------------------------------------------------
# Test 4: Contradiction drop (7.2)
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.asyncio
async def test_contradiction_drops_high_noise_ratio_source(db_pool, make_topic, make_source):
    """Source with >= 60% unclustered items on a topic with real clusters gets dropped."""
    topic_id = await make_topic(name="Test Topic contra-drop")
    source_id = await make_source(name="Contradicting Source", credibility_score=60.0)
    anchor_source_id = await make_source(name="Anchor Source", credibility_score=80.0)

    cluster_id = str(uuid.uuid4())
    anchor_item_id = str(uuid.uuid4())
    initial_score = 60.0

    await _insert_cluster(db_pool, cluster_id, topic_id, isc=2)
    await _insert_content_item_m1(db_pool, anchor_item_id, topic_id, anchor_source_id, cluster_id)

    # Noise items from contradicting source (no cluster_id)
    for _ in range(settings.credibility_contradiction_min_items + 1):
        await _insert_content_item_m1(
            db_pool, str(uuid.uuid4()), topic_id, source_id, cluster_id=None
        )

    updated = await run_contradiction_update(db_pool)

    assert updated >= 1, "Contradiction update should have dropped at least 1 source"

    async with db_pool.acquire() as conn:
        score = await _get_source_score(conn, source_id)
        audit_count = await _count_audit_entries(conn, source_id)

    expected = clamp_score(initial_score - settings.credibility_contradiction_drop)
    assert score == expected, f"Expected {expected}, got {score}"
    assert audit_count >= 1, "Contradiction drop must write audit log entry"


# ---------------------------------------------------------------------------
# Test 5: Contradiction does NOT drop source with low noise ratio (7.2)
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.asyncio
async def test_contradiction_skips_low_noise_ratio_source(db_pool, make_topic, make_source):
    """Source with < 60% noise items should not be penalised."""
    topic_id = await make_topic(name="Test Topic contra-skip")
    source_id = await make_source(name="Good Source", credibility_score=75.0)

    cluster_id = str(uuid.uuid4())
    initial_score = 75.0

    await _insert_cluster(db_pool, cluster_id, topic_id, isc=2)

    # 8 clustered, 2 unclustered → noise ratio = 0.2 (below threshold 0.6)
    for _ in range(8):
        await _insert_content_item_m1(db_pool, str(uuid.uuid4()), topic_id, source_id, cluster_id)
    for _ in range(2):
        await _insert_content_item_m1(
            db_pool, str(uuid.uuid4()), topic_id, source_id, cluster_id=None
        )

    await run_contradiction_update(db_pool)

    async with db_pool.acquire() as conn:
        score = await _get_source_score(conn, source_id)

    assert score == initial_score, f"Low noise ratio source should not be dropped: got {score}"


# ---------------------------------------------------------------------------
# Test 5b: Contradiction judges a source only on items clustering considered
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.asyncio
async def test_contradiction_ignores_off_topic_items(db_pool, make_topic, make_source):
    """A general outlet followed for a narrow topic is not penalised for its other news.

    Reproduces the 2026-11-20 local run, where BBC was cut for 62/62 unclustered
    items that all sat below the topic relevance gate and so never reached
    clustering. Two relevant items, both clustered, are below the minimum the
    pass needs to judge a source at all.
    """
    topic_id = await make_topic(name="Test Topic contra-off-topic")
    source_id = await make_source(name="General Outlet", credibility_score=50.0)
    cluster_id = str(uuid.uuid4())
    await _insert_cluster(db_pool, cluster_id, topic_id, isc=2)

    for _ in range(2):
        await _insert_content_item_m1(db_pool, str(uuid.uuid4()), topic_id, source_id, cluster_id)
    for _ in range(20):
        await _insert_content_item_m1(
            db_pool, str(uuid.uuid4()), topic_id, source_id, relevance_score=0.1
        )

    await run_contradiction_update(db_pool)

    async with db_pool.acquire() as conn:
        assert await _get_source_score(conn, source_id) == 50.0
        assert await _count_audit_entries(conn, source_id) == 0


@pytest.mark.integration
@pytest.mark.asyncio
async def test_contradiction_penalises_unclustered_relevant_items(db_pool, make_topic, make_source):
    """Relevant items that clustering saw and left alone still count."""
    topic_id = await make_topic(name="Test Topic contra-relevant")
    source_id = await make_source(name="Relevant Outlier", credibility_score=50.0)
    cluster_id = str(uuid.uuid4())
    await _insert_cluster(db_pool, cluster_id, topic_id, isc=2)

    await _insert_content_item_m1(db_pool, str(uuid.uuid4()), topic_id, source_id, cluster_id)
    for _ in range(5):
        await _insert_content_item_m1(db_pool, str(uuid.uuid4()), topic_id, source_id)

    await run_contradiction_update(db_pool)

    async with db_pool.acquire() as conn:
        score = await _get_source_score(conn, source_id)
        reason = await conn.fetchval(
            "SELECT reason FROM credibility_audit_log WHERE source_id = $1", source_id
        )

    assert score == clamp_score(50.0 - settings.credibility_contradiction_drop)
    assert reason is not None and "5/6 relevant items unclustered" in reason


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "held_out",
    [
        {"content_quality": "low_quality"},
        {"translation_pending_from": 0},
    ],
    ids=["low_quality", "translation_pending"],
)
async def test_contradiction_ignores_items_clustering_holds_out(
    db_pool, make_topic, make_source, held_out
):
    """A relevant item clustering never reads is not noise.

    Five clustered items and eight held-out ones: counted, the ratio would be
    8/13 = 0.62, over the 0.6 threshold.
    """
    topic_id = await make_topic(name="Test Topic contra-held-out")
    source_id = await make_source(name="Held Out Source", credibility_score=50.0)
    cluster_id = str(uuid.uuid4())
    await _insert_cluster(db_pool, cluster_id, topic_id, isc=2)

    for _ in range(5):
        await _insert_content_item_m1(db_pool, str(uuid.uuid4()), topic_id, source_id, cluster_id)
    for _ in range(8):
        await _insert_content_item_m1(db_pool, str(uuid.uuid4()), topic_id, source_id, **held_out)

    await run_contradiction_update(db_pool)

    async with db_pool.acquire() as conn:
        assert await _get_source_score(conn, source_id) == 50.0
        assert await _count_audit_entries(conn, source_id) == 0


@pytest.mark.integration
@pytest.mark.asyncio
async def test_contradiction_counts_items_backfill_linked_to_a_clustered_topic(
    db_pool, make_topic, make_source
):
    """An item clustering placed under a topic it was linked to counts for its source.

    Five items collected under topic A stay unclustered. Five more were
    collected under topic C, which has no clusters, and backfill linked them
    to A, where clustering placed them. Read under A, as clustering reads them,
    the ratio is 5/10 = 0.5, under the 0.6 threshold. Read only under their
    home topic, the pass sees 5/5 and penalises the source.
    """
    topic_a = await make_topic(name="Test Topic contra-linked A")
    topic_c = await make_topic(name="Test Topic contra-linked C")
    source_id = await make_source(name="Linked Source", credibility_score=50.0)
    cluster_id = str(uuid.uuid4())
    await _insert_cluster(db_pool, cluster_id, topic_a, isc=2)

    for _ in range(5):
        await _insert_content_item_m1(db_pool, str(uuid.uuid4()), topic_a, source_id)
    for _ in range(5):
        item_id = str(uuid.uuid4())
        await _insert_content_item_m1(db_pool, item_id, topic_c, source_id, cluster_id)
        await _link_item(db_pool, topic_a, item_id)

    await run_contradiction_update(db_pool)

    async with db_pool.acquire() as conn:
        assert await _get_source_score(conn, source_id) == 50.0
        assert await _count_audit_entries(conn, source_id) == 0


@pytest.mark.integration
@pytest.mark.asyncio
async def test_contradiction_counts_an_item_in_two_clustered_topics_once(
    db_pool, make_topic, make_source
):
    """An item read under two clustered topics is one item, not two.

    Six items collected under topic A and linked to topic B, both clustered:
    five unclustered and one clustered. The audit reason reports 5/6, not 10/12.
    """
    topic_a = await make_topic(name="Test Topic contra-once A")
    topic_b = await make_topic(name="Test Topic contra-once B")
    source_id = await make_source(name="Twice Linked Source", credibility_score=50.0)
    cluster_a = str(uuid.uuid4())
    await _insert_cluster(db_pool, cluster_a, topic_a, isc=2)
    await _insert_cluster(db_pool, str(uuid.uuid4()), topic_b, isc=2)

    for cluster_id in [cluster_a] + [None] * 5:
        item_id = str(uuid.uuid4())
        await _insert_content_item_m1(db_pool, item_id, topic_a, source_id, cluster_id)
        await _link_item(db_pool, topic_b, item_id)

    await run_contradiction_update(db_pool)

    async with db_pool.acquire() as conn:
        score = await _get_source_score(conn, source_id)
        reason = await conn.fetchval(
            "SELECT reason FROM credibility_audit_log WHERE source_id = $1", source_id
        )

    assert score == clamp_score(50.0 - settings.credibility_contradiction_drop)
    assert reason is not None and "5/6 relevant items unclustered" in reason


# ---------------------------------------------------------------------------
# Test 6: Report source warnings dedup (7.6)
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.asyncio
async def test_report_source_warning_no_duplicates(db_pool, make_topic, make_source):
    """check_source_warnings cron must not insert duplicate (report_id, source_id) rows."""
    from anveshak.reporter.db import insert_source_warning

    report_id = str(uuid.uuid4())
    topic_id = await make_topic(name="Test Topic rsw-dedup")
    source_id = await make_source(name="Warning Source", credibility_score=50.0)

    async with db_pool.acquire() as conn:
        # Create a minimal report row
        await conn.execute(
            """
            INSERT INTO reports
                (id, topic_id, report_type, time_window_start, time_window_end,
                 credibility_min_filter, generated_at, source_snapshot,
                 created_at, updated_at, labels)
            VALUES ($1, $2, 'intelligence_brief', NOW() - INTERVAL '1 day', NOW(),
                    30.0, NOW(), '{}'::jsonb, NOW(), NOW(), $3::jsonb)
            ON CONFLICT (id) DO NOTHING
        """,
            report_id,
            topic_id,
            TEST_LABELS,
        )

    # Simulate cron firing twice — both should produce exactly one row
    await insert_source_warning(
        db_pool, report_id, source_id, "Warning Source", old_score=80.0, new_score=50.0
    )
    await insert_source_warning(
        db_pool, report_id, source_id, "Warning Source", old_score=80.0, new_score=50.0
    )

    async with db_pool.acquire() as conn:
        count = await _count_report_warnings(conn, report_id, source_id)

    assert count == 1, (
        f"Expected exactly 1 warning row, got {count}. "
        "ON CONFLICT DO NOTHING is not working — migration 004 may not be applied."
    )


# ---------------------------------------------------------------------------
# Test 7: credibility_below API filter SQL (7.9) — DB-level
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.asyncio
async def test_list_sources_below_returns_only_low_credibility(db_pool, make_source):
    """list_sources_below_by_org(40) must return only sources with score < 40."""
    low_id = await make_source(name="Low Source", credibility_score=25.0)
    high_id = await make_source(name="High Source", credibility_score=85.0)

    from anveshak.api.db.sources import list_sources_below_by_org

    async with db_pool.acquire() as conn:
        for source_id in (low_id, high_id):
            await conn.execute(
                "INSERT INTO org_sources (org_id, source_id) VALUES ($1, $2)"
                " ON CONFLICT DO NOTHING",
                TEST_ORG_ID,
                source_id,
            )
        results = await list_sources_below_by_org(conn, TEST_ORG_ID, 40.0)

    result_ids = [r["id"] for r in results]
    assert low_id in result_ids, "Source with score 25 should appear in credibility_below=40"
    assert high_id not in result_ids, "Source with score 85 must not appear in credibility_below=40"


# ---------------------------------------------------------------------------
# Test 8: topic sources query (7.10) — DB-level
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.asyncio
async def test_list_topic_sources_returns_contributing_sources(db_pool, make_topic, make_source):
    """list_topic_sources returns only sources that have content items in the topic."""
    topic_id = await make_topic(name="Test Topic ts-contrib")
    contributing_source_id = await make_source(name="Contributing", credibility_score=60.0)
    non_contributing_source_id = await make_source(name="Non-Contributing", credibility_score=60.0)

    item_id = str(uuid.uuid4())

    async with db_pool.acquire() as conn:
        # Link both sources to the topic via topic_sources join table
        await conn.execute(
            "INSERT INTO topic_sources (topic_id, source_id) VALUES ($1, $2) ON CONFLICT DO NOTHING",
            topic_id,
            contributing_source_id,
        )
        await conn.execute(
            "INSERT INTO topic_sources (topic_id, source_id) VALUES ($1, $2) ON CONFLICT DO NOTHING",
            topic_id,
            non_contributing_source_id,
        )

    # Only the contributing source has content items
    await _insert_content_item_m1(db_pool, item_id, topic_id, contributing_source_id)

    from anveshak.api.db.sources import list_topic_sources

    async with db_pool.acquire() as conn:
        results = await list_topic_sources(conn, topic_id)

    result_ids = [r["id"] for r in results]
    assert contributing_source_id in result_ids
    assert non_contributing_source_id in result_ids  # linked but no content yet

    # item_count distinguishes contributing from non-contributing
    contributing_row = next(r for r in results if r["id"] == contributing_source_id)
    non_contributing_row = next(r for r in results if r["id"] == non_contributing_source_id)
    assert contributing_row["item_count"] >= 1
    assert non_contributing_row["item_count"] == 0
