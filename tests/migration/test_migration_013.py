"""Migration 013 tests - remove signals that repeat earlier evidence (#73).

The detectors used to re-fire on unchanged evidence once the 24 hour window
passed. They no longer do, and this migration removes the repeats they wrote
before, by the same rule. It runs here inside a transaction that is rolled
back, so it is exercised against the real schema without touching what is
stored.

Requires: make up (PostgreSQL running with migrations applied)
"""

from __future__ import annotations

import importlib.util
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType

import pytest

pytestmark = [pytest.mark.migration, pytest.mark.asyncio]

MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "services"
    / "api"
    / "migrations"
    / "versions"
    / "013_remove_repeated_signals.py"
)

LABELS = '{"classification":"OPEN","domain":"osint","owner_org":"anveshak"}'
DAY_ONE = datetime(2026, 7, 10, tzinfo=UTC)


def _migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_013", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
async def topic(db_conn, ensure_org):
    """Created inside the rolled-back transaction. A committed topic would be
    deleted at teardown while that transaction still held locks on its rows."""
    topic_id = str(uuid.uuid4())
    await db_conn.execute(
        "INSERT INTO topics (id, name, keywords, signal_threshold, status, org_id, labels) "
        "VALUES ($1, 'Migration 013 Test Topic', ARRAY['test'], 2, 'active', $2, $3::jsonb)",
        topic_id,
        ensure_org,
        LABELS,
    )
    return topic_id


async def _cluster(conn, topic_id: str) -> str:
    cluster_id = str(uuid.uuid4())
    await conn.execute(
        "INSERT INTO narrative_clusters (id, topic_id, label, item_count, "
        "independent_source_count, created_at, updated_at, labels) "
        "VALUES ($1, $2, 'Migration 013 cluster', 0, 0, NOW(), NOW(), $3::jsonb)",
        cluster_id,
        topic_id,
        LABELS,
    )
    return cluster_id


async def _signal(
    conn, topic_id: str, cluster_id: str, signal_type: str, evidence: dict, week: int
) -> str:
    signal_id = str(uuid.uuid4())
    await conn.execute(
        "INSERT INTO signals (id, topic_id, cluster_id, signal_type, description, evidence, "
        "created_at, updated_at, labels) "
        "VALUES ($1, $2, $3, $4, 'd', $5::jsonb, $6, $6, $7::jsonb)",
        signal_id,
        topic_id,
        cluster_id,
        signal_type,
        json.dumps(evidence),
        DAY_ONE + timedelta(weeks=week),
        LABELS,
    )
    return signal_id


async def _remaining(conn, signal_ids: list[str]) -> list[str]:
    for statement in _migration().UPGRADE_STATEMENTS:
        await conn.execute(statement)
    rows = await conn.fetch(
        "SELECT id FROM signals WHERE id = ANY($1::text[]) ORDER BY created_at", signal_ids
    )
    return [r["id"] for r in rows]


async def test_a_repeated_source_count_is_removed(db_conn, topic):
    cluster = await _cluster(db_conn, topic)
    ids = [
        await _signal(
            db_conn,
            topic,
            cluster,
            "multi_source_convergence",
            {"independent_source_count": n},
            week,
        )
        for week, n in enumerate([3, 3, 5, 4, 5, 6])
    ]

    assert await _remaining(db_conn, ids) == [ids[0], ids[2], ids[5]]


async def test_a_call_naming_only_items_already_named_is_removed(db_conn, topic):
    cluster = await _cluster(db_conn, topic)
    ids = [
        await _signal(
            db_conn, topic, cluster, "mobilization_call", {"content_item_ids": items}, week
        )
        for week, items in enumerate([["a", "b"], ["b", "a"], ["a", "c"], ["c"], []])
    ]

    assert await _remaining(db_conn, ids) == [ids[0], ids[2]]


async def test_unchanged_amplification_is_removed(db_conn, topic):
    cluster = await _cluster(db_conn, topic)
    ids = [
        await _signal(
            db_conn,
            topic,
            cluster,
            "manufactured_narrative",
            {"item_count": items, "account_count": accounts},
            week,
        )
        for week, (items, accounts) in enumerate([(15, 5), (15, 5), (20, 5), (18, 6)])
    ]

    assert await _remaining(db_conn, ids) == [ids[0], ids[2], ids[3]]


async def test_a_repeated_cross_topic_pair_is_removed(db_conn, topic):
    cluster = await _cluster(db_conn, topic)
    ids = [
        await _signal(db_conn, topic, cluster, "cross_topic_convergence", {"cluster_b_id": b}, week)
        for week, b in enumerate(["b1", "b1", "b2"])
    ]

    assert await _remaining(db_conn, ids) == [ids[0], ids[2]]


async def test_repeats_on_different_clusters_are_kept(db_conn, topic):
    first = await _cluster(db_conn, topic)
    second = await _cluster(db_conn, topic)
    ids = [
        await _signal(
            db_conn, topic, first, "multi_source_convergence", {"independent_source_count": 3}, 0
        ),
        await _signal(
            db_conn, topic, second, "multi_source_convergence", {"independent_source_count": 3}, 1
        ),
    ]

    assert await _remaining(db_conn, ids) == ids


async def _case_file(conn, topic_id: str, signal_ids: list[str]) -> str:
    tracker_id = str(uuid.uuid4())
    await conn.execute(
        "INSERT INTO trackers (id, case_number, topic_id, title, created_by) "
        "VALUES ($1, $1, $2, 'Migration 013 case', 'user-013')",
        tracker_id,
        topic_id,
    )
    for signal_id in signal_ids:
        await conn.execute(
            "INSERT INTO tracker_signals (tracker_id, signal_id, linked_at) VALUES ($1, $2, NOW())",
            tracker_id,
            signal_id,
        )
    return tracker_id


async def _linked(conn, tracker_id: str) -> set[str]:
    rows = await conn.fetch(
        "SELECT signal_id FROM tracker_signals WHERE tracker_id = $1", tracker_id
    )
    return {r["signal_id"] for r in rows}


async def test_a_case_file_holding_a_repeat_keeps_the_evidence(db_conn, topic):
    """The repeat goes, and the case file is linked to the signal it repeated."""
    cluster = await _cluster(db_conn, topic)
    ids = [
        await _signal(
            db_conn,
            topic,
            cluster,
            "multi_source_convergence",
            {"independent_source_count": n},
            week,
        )
        for week, n in enumerate([3, 5, 5])
    ]
    tracker_id = await _case_file(db_conn, topic, [ids[2]])

    assert await _remaining(db_conn, ids) == [ids[0], ids[1]]
    assert await _linked(db_conn, tracker_id) == {ids[0], ids[1]}


async def test_a_case_file_holding_every_signal_loses_only_the_repeats(db_conn, topic):
    cluster = await _cluster(db_conn, topic)
    ids = [
        await _signal(
            db_conn, topic, cluster, "mobilization_call", {"content_item_ids": items}, week
        )
        for week, items in enumerate([["a"], ["a"], ["a", "b"]])
    ]
    tracker_id = await _case_file(db_conn, topic, ids)

    assert await _remaining(db_conn, ids) == [ids[0], ids[2]]
    assert await _linked(db_conn, tracker_id) == {ids[0], ids[2]}


async def _audited(conn, tracker_id: str) -> set[str]:
    rows = await conn.fetch(
        "SELECT detail->>'signal_id' AS signal_id FROM tracker_audit_log "
        "WHERE tracker_id = $1 AND action = 'signal_linked' AND actor_id = 'migration:013'",
        tracker_id,
    )
    return {r["signal_id"] for r in rows}


async def test_each_link_the_migration_adds_is_audited(db_conn, topic):
    cluster = await _cluster(db_conn, topic)
    ids = [
        await _signal(
            db_conn,
            topic,
            cluster,
            "multi_source_convergence",
            {"independent_source_count": n},
            week,
        )
        for week, n in enumerate([3, 5, 5])
    ]
    tracker_id = await _case_file(db_conn, topic, [ids[1], ids[2]])

    await _remaining(db_conn, ids)

    # ids[1] was already linked, so only ids[0] is a link the migration added.
    assert await _audited(db_conn, tracker_id) == {ids[0]}


async def test_the_downgrade_restores_what_was_removed(db_conn, topic):
    cluster = await _cluster(db_conn, topic)
    ids = [
        await _signal(
            db_conn,
            topic,
            cluster,
            "multi_source_convergence",
            {"independent_source_count": 3},
            week,
        )
        for week in range(2)
    ]
    await db_conn.execute("UPDATE signals SET status = 'dismissed' WHERE id = $1", ids[1])
    tracker_id = await _case_file(db_conn, topic, [ids[1]])

    assert await _remaining(db_conn, ids) == [ids[0]]
    for statement in _migration().RESTORE_STATEMENTS:
        await db_conn.execute(statement)

    rows = await db_conn.fetch(
        "SELECT id, status, cluster_id FROM signals WHERE id = ANY($1::text[]) ORDER BY created_at",
        ids,
    )
    assert [(r["id"], r["status"], r["cluster_id"]) for r in rows] == [
        (ids[0], "new", cluster),
        (ids[1], "dismissed", cluster),
    ]
    assert ids[1] in await _linked(db_conn, tracker_id)
