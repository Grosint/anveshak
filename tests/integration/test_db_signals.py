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

from tests.conftest import LABELS_JSON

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
        LABELS_JSON,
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
        LABELS_JSON,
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
        LABELS_JSON,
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
