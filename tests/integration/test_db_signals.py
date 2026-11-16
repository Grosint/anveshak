"""Integration tests — signals DB repository against real PostgreSQL.

Replaces tests/unit/test_db_signals.py which only tested mocks.
Exercises real SQL: signal INSERT, list with JOIN, status transitions, enrichment.

Uses db_conn (transaction-rollback) fixture — all test data is auto-rolled back,
zero cleanup needed.

Requires: make up (PostgreSQL running)
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from anveshak.api.db.signals import (
    acknowledge_signal,
    dismiss_signal,
    list_signals_by_org,
)

from tests.conftest import TEST_LABELS

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

ORG_ID = "org-integration-test"


async def _setup_signal(conn, topic_id: str, cluster_id: str, signal_id: str) -> None:
    """Insert a topic, cluster, and signal for testing."""
    await conn.execute(
        """
        INSERT INTO organizations (id, name, slug, created_at, updated_at, labels)
        VALUES ('org-integration-test', 'Integration Test Org', 'integration-test', NOW(), NOW(),
                '{"classification":"OPEN","domain":"osint","owner_org":"anveshak"}'::jsonb)
        ON CONFLICT (id) DO NOTHING
        """,
    )
    await conn.execute(
        """
        INSERT INTO topics (id, name, keywords, signal_threshold, created_at, updated_at, labels, org_id)
        VALUES ($1, $2, '{}', 2, NOW(), NOW(), $3::jsonb, $4)
        ON CONFLICT (id) DO NOTHING
        """,
        topic_id,
        f"Signal Test {topic_id[:8]}",
        TEST_LABELS,
        ORG_ID,
    )
    await conn.execute(
        """
        INSERT INTO narrative_clusters
            (id, topic_id, label, item_count, independent_source_count,
             created_at, updated_at, labels)
        VALUES ($1, $2, 'Test Cluster', 5, 3, NOW(), NOW(), $3::jsonb)
        ON CONFLICT (id) DO NOTHING
        """,
        cluster_id,
        topic_id,
        TEST_LABELS,
    )
    await conn.execute(
        """
        INSERT INTO signals
            (id, topic_id, cluster_id, signal_type, description, evidence,
             status, created_at, updated_at, labels)
        VALUES ($1, $2, $3, 'multi_source_convergence',
                'Test signal for integration testing', '{}',
                'new', NOW(), NOW(), $4::jsonb)
        """,
        signal_id,
        topic_id,
        cluster_id,
        TEST_LABELS,
    )


# ---------------------------------------------------------------------------
# Tests — all use db_conn (transaction rollback, zero cleanup)
# ---------------------------------------------------------------------------


async def test_list_signals_returns_enriched_data(db_conn):
    """list_signals_by_org should return signal with cluster label and topic name from JOINs."""
    topic_id = str(uuid.uuid4())
    cluster_id = str(uuid.uuid4())
    signal_id = str(uuid.uuid4())

    await _setup_signal(db_conn, topic_id, cluster_id, signal_id)
    # Paginated: it returns (rows, total), not a bare list.
    result, total = await list_signals_by_org(db_conn, "new", ORG_ID)

    assert total >= 1
    matching = [s for s in result if s["id"] == signal_id]
    assert len(matching) == 1, f"Signal {signal_id} not found in list_signals_by_org results"
    sig = matching[0]
    assert sig["cluster_label"] == "Test Cluster"
    assert sig["topic_name"] == f"Signal Test {topic_id[:8]}"
    assert sig["independent_source_count"] == 3
    assert sig["cluster_item_count"] == 5

    other_org, _ = await list_signals_by_org(db_conn, "new", "org-that-does-not-own-it")
    assert signal_id not in {s["id"] for s in other_org}


async def test_acknowledge_signal_transitions_status(db_conn):
    """acknowledge_signal should change status from 'new' to 'acknowledged'."""
    topic_id = str(uuid.uuid4())
    cluster_id = str(uuid.uuid4())
    signal_id = str(uuid.uuid4())
    now = datetime.now(UTC)

    await _setup_signal(db_conn, topic_id, cluster_id, signal_id)
    result = await acknowledge_signal(db_conn, signal_id, now)

    assert result is not None, "Signal should be found and acknowledged"
    row = await db_conn.fetchrow("SELECT status FROM signals WHERE id=$1", signal_id)
    assert row["status"] == "acknowledged"


async def test_acknowledge_nonexistent_signal_returns_none(db_conn):
    """acknowledge_signal with bad ID → None, no crash."""
    result = await acknowledge_signal(db_conn, "nonexistent-signal", datetime.now(UTC))
    assert result is None


async def test_dismiss_signal_transitions_status(db_conn):
    """dismiss_signal should change status from 'new' to 'dismissed'."""
    topic_id = str(uuid.uuid4())
    cluster_id = str(uuid.uuid4())
    signal_id = str(uuid.uuid4())
    now = datetime.now(UTC)

    await _setup_signal(db_conn, topic_id, cluster_id, signal_id)
    result = await dismiss_signal(db_conn, signal_id, now)

    assert result is not None
    row = await db_conn.fetchrow("SELECT status FROM signals WHERE id=$1", signal_id)
    assert row["status"] == "dismissed"


async def test_list_signals_empty_when_no_matching_status(db_conn):
    """list_signals_by_org with status that has no matches → empty page, zero total."""
    result, total = await list_signals_by_org(db_conn, "nonexistent_status", ORG_ID)
    assert result == []
    assert total == 0


async def test_identifier_signal_lists_the_sources_of_its_identifier_cluster(db_conn):
    """An identifier signal has no narrative cluster; its evidence names the identifier cluster.

    The card showed "0 of 2 independent sources" and no source chips because
    enrichment only followed narrative_cluster_id. ADR 0012 made
    evidence->>'identifier_cluster_id' readable, so enrichment follows it.
    """
    topic_id, cluster_id, signal_id = (str(uuid.uuid4()) for _ in range(3))
    await _setup_signal(db_conn, topic_id, cluster_id, str(uuid.uuid4()))

    identifier_cluster_id = str(uuid.uuid4())
    await db_conn.execute(
        """INSERT INTO identifier_clusters
               (id, topic_id, identifier_type, identifier_value, source_count,
                content_item_count, first_seen_at, last_seen_at)
           VALUES ($1, $2, 'TELEGRAM_HANDLE', 'gupta_rekha', 2, 2, NOW(), NOW())""",
        identifier_cluster_id,
        topic_id,
    )
    captured = [datetime(2026, 11, 15, 8, tzinfo=UTC), datetime(2026, 11, 16, 9, tzinfo=UTC)]
    for name, when in zip(("India Express", "NDTV"), captured):
        source_id, item_id = str(uuid.uuid4()), str(uuid.uuid4())
        await db_conn.execute(
            """INSERT INTO sources (id, name, url_or_handle, platform, credibility_score,
                                    org_id, created_at, updated_at, labels)
               VALUES ($1, $2, $3, 'rss', 45, $4, NOW(), NOW(), $5)""",
            source_id,
            name,
            f"https://{source_id[:8]}.example.com/feed",
            ORG_ID,
            TEST_LABELS,
        )
        await db_conn.execute(
            """INSERT INTO content_items
                   (id, topic_id, source_id, raw_text, clean_text, content_hash, url,
                    captured_at, credibility_score_at_capture, org_id, labels,
                    content_quality, quality_gate, quality_ruleset)
               VALUES ($1, $2, $3, 't', 't', $4, $5, $6, 45, $7, $8,
                       'good', 'passed', 'test:fixture')""",
            item_id,
            topic_id,
            source_id,
            item_id,
            f"https://example.com/{item_id}",
            when,
            ORG_ID,
            TEST_LABELS,
        )
        await db_conn.execute(
            """INSERT INTO identifier_cluster_items
                   (identifier_cluster_id, content_item_id, source_id)
               VALUES ($1, $2, $3)""",
            identifier_cluster_id,
            item_id,
            source_id,
        )
    await db_conn.execute(
        """INSERT INTO signals (id, topic_id, cluster_id, signal_type, description, evidence,
                                status, created_at, updated_at, labels)
           VALUES ($1, $2, NULL, 'identifier_convergence', 'Identifier signal', $3,
                   'new', NOW(), NOW(), $4)""",
        signal_id,
        topic_id,
        {"identifier_cluster_id": identifier_cluster_id, "source_count": 2},
        TEST_LABELS,
    )

    result, _ = await list_signals_by_org(db_conn, "new", ORG_ID, limit=500)

    sig = next(s for s in result if s["id"] == signal_id)
    assert sorted(s["platform"] for s in sig["sources"]) == ["rss", "rss"]
    assert len(sig["sources"]) == 2
    assert sig["first_seen"] == captured[0].isoformat()
    assert sig["last_seen"] == captured[1].isoformat()
