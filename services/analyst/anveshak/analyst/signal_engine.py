"""Signal engine — threshold-based intelligence notifications (Phase 2, criteria 2.11–2.20).

Responsibilities:
  - Poll narrative_clusters for threshold breaches
  - Deduplicate signals within a 24h window (criteria 2.13), and never
    re-fire on evidence an earlier signal already reported (#73)
  - Insert into signals table
  - Push WebSocket notifications via injected broadcast function
  - Status flow: new → acknowledged → dismissed only (criteria 2.14)
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Any

import asyncpg
import structlog
from anveshak.clock import resolve_reference_time
from anveshak.db import DBConnection

from .identifier_signals import check_identifier_signals
from .manufactured import check_manufactured_narratives
from .metrics import analyst_signals_fired_total
from .mobilization import check_mobilization_calls
from .settings import settings
from .signal_writer import (
    SQL_DUPLICATE_TOPIC_SIGNAL_CHECK,
    SQL_INSERT_SIGNAL,
    BroadcastFn,
    earlier_signal_evidence,
    is_duplicate_signal,
)
from .template_signals import check_template_signals

log = structlog.get_logger(__name__)

# ---------------------------------------------------------------------------
# SQL — module-level constants
# ---------------------------------------------------------------------------

# Clusters that exceed topic threshold and have not already fired a signal
# within the dedup window (criteria 2.11, 2.12, 2.13).
SQL_BREACHING_CLUSTERS = """
    SELECT
        nc.id           AS cluster_id,
        nc.topic_id,
        nc.label,
        nc.independent_source_count,
        t.signal_threshold
    FROM narrative_clusters nc
    JOIN topics t ON t.id = nc.topic_id
    WHERE nc.independent_source_count >= t.signal_threshold
      AND t.status = 'active'
      AND nc.archived_at IS NULL
"""

SQL_MISSED_SIGNALS = """
    SELECT id, topic_id, cluster_id, signal_type, description, status,
           created_at
    FROM signals
    WHERE created_at > $1
      AND status = 'new'
    ORDER BY created_at ASC
"""

_SIGNAL_TYPE_MULTI_SOURCE = "multi_source_convergence"
_SIGNAL_TYPE_CROSS_TOPIC = "cross_topic_convergence"
# Named for what it measures. The old name described a proxy.
_SIGNAL_TYPE_HOSTILITY_SHIFT = "hostility_shift"

SQL_ACTIVE_TOPICS = "SELECT id FROM topics WHERE status = 'active'"

# Hostility rather than the English lexicon score. NULL means the item was
# not measured, and averaging it as 0.0 would invent calm that was never
# observed, so it is excluded rather than coalesced.
SQL_HOSTILITY_BASELINE = """
    SELECT AVG(hostility)::float AS baseline_avg,
           COUNT(*)              AS sample_count
    FROM content_items
    WHERE (topic_id = $1
       OR id IN (SELECT content_item_id FROM topic_content_items WHERE topic_id = $1))
      AND captured_at >= $3::timestamptz - make_interval(days => $2)
      AND hostility IS NOT NULL
"""

SQL_HOSTILITY_RECENT = """
    SELECT AVG(hostility)::float AS recent_avg,
           COUNT(*)              AS sample_count
    FROM content_items
    WHERE (topic_id = $1
       OR id IN (SELECT content_item_id FROM topic_content_items WHERE topic_id = $1))
      AND captured_at >= $3::timestamptz - make_interval(hours => $2)
      AND hostility IS NOT NULL
"""

# ---------------------------------------------------------------------------
# Core functions (all pure / injectable — unit-testable)
# ---------------------------------------------------------------------------


def adds_an_independent_source(
    independent_source_count: int, earlier: list[dict[str, Any]]
) -> bool:
    """True when the cluster is confirmed by more sources than any earlier convergence said.

    A convergence reports how many independent sources confirm the cluster,
    so the same count again is the same confirmation, and a lower one is
    none (#73).
    """
    reported = [
        e["independent_source_count"]
        for e in earlier
        if isinstance(e.get("independent_source_count"), int)
    ]
    return not reported or independent_source_count > max(reported)


def build_signal_payload(
    signal_id: str,
    topic_id: str,
    cluster_id: str,
    independent_source_count: int,
    label: str,
) -> dict:
    """Build the WebSocket push message (criteria 2.19).

    Schema: {"type": "signal", "signal_id": ..., "topic_id": ..., "severity": ...}
    Severity: HIGH when isc >= 3, MEDIUM otherwise.
    """
    severity = "HIGH" if independent_source_count >= 3 else "MEDIUM"
    return {
        "type": "signal",
        "signal_id": signal_id,
        "topic_id": topic_id,
        "cluster_id": cluster_id,
        "cluster_label": label,
        "severity": severity,
        "independent_source_count": independent_source_count,
    }


async def fire_signal(
    conn: DBConnection,
    topic_id: str,
    cluster_id: str,
    cluster_label: str,
    independent_source_count: int,
    now: datetime,
) -> str | None:
    """Insert a new signal row. Returns signal_id, or None if deduplicated.

    Criteria 2.12, 2.13. `now` is both the dedup anchor and the row's
    created_at, so a Signal carries the date its evidence existed.
    """
    signal_type = _SIGNAL_TYPE_MULTI_SOURCE

    if await is_duplicate_signal(conn, cluster_id, signal_type, now):
        log.debug(
            "signal_engine.dedup_skipped",
            cluster_id=cluster_id,
            signal_type=signal_type,
        )
        return None

    earlier = await earlier_signal_evidence(conn, cluster_id, signal_type, now)
    if not adds_an_independent_source(independent_source_count, earlier):
        log.debug(
            "signal_engine.unchanged_evidence_skipped",
            cluster_id=cluster_id,
            signal_type=signal_type,
            independent_source_count=independent_source_count,
        )
        return None

    signal_id = str(uuid.uuid4())
    description = (
        f"Cluster '{cluster_label}' confirmed by "
        f"{independent_source_count} independent source platforms"
    )
    evidence = json.dumps(
        {
            "cluster_id": cluster_id,
            "independent_source_count": independent_source_count,
        }
    )

    await conn.execute(
        SQL_INSERT_SIGNAL,
        signal_id,
        topic_id,
        cluster_id,
        signal_type,
        description,
        evidence,
        now,
    )

    analyst_signals_fired_total.labels(severity="HIGH").inc()
    log.info(
        "signal_engine.signal_fired",
        signal_id=signal_id,
        topic_id=topic_id,
        cluster_id=cluster_id,
        independent_source_count=independent_source_count,
    )
    return signal_id


# ---------------------------------------------------------------------------
# Check cycle (one pass — called by polling loop)
# ---------------------------------------------------------------------------


async def check_signals(
    pool: asyncpg.Pool,
    broadcast: BroadcastFn,
    reference_time: datetime | None = None,
) -> int:
    """One signal-check pass. Returns count of signals fired.

    Criteria 2.11–2.18. reference_time is the time this pass treats as now,
    defaulting to the current time. See ADR 0003.
    """
    fired = 0
    now = resolve_reference_time(reference_time)

    async with pool.acquire() as conn:
        clusters = await conn.fetch(SQL_BREACHING_CLUSTERS)

        for row in clusters:
            cluster_id: str = row["cluster_id"]
            topic_id: str = row["topic_id"]
            label: str = row["label"] or f"Cluster {cluster_id[:8]}"
            isc: int = row["independent_source_count"]

            signal_id = await fire_signal(
                conn=conn,
                topic_id=topic_id,
                cluster_id=cluster_id,
                cluster_label=label,
                independent_source_count=isc,
                now=now,
            )

            if signal_id:
                payload = build_signal_payload(signal_id, topic_id, cluster_id, isc, label)
                try:
                    await broadcast(payload)
                except Exception as exc:
                    log.warning(
                        "signal_engine.broadcast_failed",
                        signal_id=signal_id,
                        error=str(exc),
                    )
                fired += 1

    return fired


# ---------------------------------------------------------------------------
# Sentiment shift detection
# ---------------------------------------------------------------------------


def hostility_shift_delta(*, baseline: float, recent: float) -> float:
    """Signed change in mean hostility. Positive means escalation.

    Written out as a named function because the direction is the whole point:
    the old signal fired when a sentiment score dropped, and the replacement
    fires when hostility rises. Getting the sign wrong would alert on
    discourse calming down.
    """
    return recent - baseline


async def check_hostility_shifts(
    pool: asyncpg.Pool,
    broadcast: BroadcastFn,
    reference_time: datetime | None = None,
) -> int:
    """Check all active topics for a rise in mean hostility.

    Returns count of signals fired. Issue #30.

    Both windows are measured back from reference_time, so a Replay stage
    compares the period that actually preceded it rather than the minute the
    corpus was imported. Their relationship is unchanged: the baseline still
    spans baseline_days back from the reference time and the recent window
    still sits inside it. Defaults to the current time. See ADR 0003.
    """
    fired = 0
    now = resolve_reference_time(reference_time)
    async with pool.acquire() as conn:
        topics = await conn.fetch(SQL_ACTIVE_TOPICS)
        for topic_row in topics:
            topic_id: str = topic_row["id"]

            # Dedup: skip if hostility_shift already fired for this topic in 24h
            existing = await conn.fetchrow(
                SQL_DUPLICATE_TOPIC_SIGNAL_CHECK,
                topic_id,
                _SIGNAL_TYPE_HOSTILITY_SHIFT,
                now,
            )
            if existing:
                continue

            baseline = await conn.fetchrow(
                SQL_HOSTILITY_BASELINE,
                topic_id,
                settings.hostility_shift_baseline_days,
                now,
            )
            recent = await conn.fetchrow(
                SQL_HOSTILITY_RECENT,
                topic_id,
                settings.hostility_shift_window_hours,
                now,
            )

            if not baseline or not recent:
                continue
            baseline_avg = baseline["baseline_avg"]
            recent_avg = recent["recent_avg"]
            if baseline_avg is None or recent_avg is None:
                # Nothing scored in one window or the other. Stance and
                # hostility only run on clusters above their size threshold,
                # so a quiet topic legitimately has nothing to compare.
                continue

            rise = hostility_shift_delta(baseline=baseline_avg, recent=recent_avg)
            if rise < settings.hostility_shift_threshold:
                continue

            signal_id = str(uuid.uuid4())
            description = (
                f"Mean hostility rose {rise:.2f} in last "
                f"{settings.hostility_shift_window_hours}h "
                f"(baseline: {baseline_avg:.2f}, recent: {recent_avg:.2f})"
            )
            evidence = json.dumps(
                {
                    "baseline_avg": round(baseline_avg, 4),
                    "recent_avg": round(recent_avg, 4),
                    "drop": round(rise, 4),
                    "window_hours": settings.hostility_shift_window_hours,
                    "baseline_days": settings.hostility_shift_baseline_days,
                    "baseline_sample_count": baseline["sample_count"],
                    "recent_sample_count": recent["sample_count"],
                }
            )

            await conn.execute(
                SQL_INSERT_SIGNAL,
                signal_id,
                topic_id,
                None,
                _SIGNAL_TYPE_HOSTILITY_SHIFT,
                description,
                evidence,
                now,
            )
            analyst_signals_fired_total.labels(severity="MEDIUM").inc()

            payload = {
                "type": "signal",
                "signal_id": signal_id,
                "topic_id": topic_id,
                "cluster_id": None,
                "cluster_label": None,
                "severity": "MEDIUM",
                "signal_type": _SIGNAL_TYPE_HOSTILITY_SHIFT,
                "description": description,
            }
            try:
                await broadcast(payload)
            except Exception as exc:
                log.warning(
                    "signal_engine.hostility_broadcast_failed",
                    signal_id=signal_id,
                    error=str(exc),
                )
            fired += 1

    return fired


# ---------------------------------------------------------------------------
# Polling loop (long-running — called from main.py)
# ---------------------------------------------------------------------------


async def signal_engine_loop(pool: asyncpg.Pool, broadcast: BroadcastFn) -> None:
    """Infinite loop: check signals every settings.signal_check_interval_s seconds.

    Criteria 2.11. Designed to run as an asyncio task.
    """
    import asyncio

    log.info(
        "signal_engine.started",
        interval_s=settings.signal_check_interval_s,
    )
    while True:
        try:
            fired = await check_signals(pool, broadcast)
            hostility_fired = await check_hostility_shifts(pool, broadcast)
            identifier_fired = await check_identifier_signals(pool, broadcast)
            template_fired = await check_template_signals(pool, broadcast)
            manufactured_fired = await check_manufactured_narratives(pool, broadcast)
            mobilization_fired = await check_mobilization_calls(pool, broadcast)
            # Every detector's count. A term missing here makes that whole
            # feature invisible: the total is what decides whether the cycle
            # logs anything at all.
            total = (
                fired
                + hostility_fired
                + identifier_fired
                + template_fired
                + manufactured_fired
                + mobilization_fired
            )
            if total:
                log.info(
                    "signal_engine.cycle_complete",
                    signals_fired=fired,
                    hostility_signals=hostility_fired,
                    identifier_signals=identifier_fired,
                    template_signals=template_fired,
                    manufactured_signals=manufactured_fired,
                    mobilization_signals=mobilization_fired,
                )
        except Exception as exc:
            log.error("signal_engine.cycle_error", error=str(exc))

        await asyncio.sleep(settings.signal_check_interval_s)


# ---------------------------------------------------------------------------
# Missed-signal replay (criteria 2.20)
# ---------------------------------------------------------------------------


async def fetch_missed_signals(
    conn: DBConnection,
    since: datetime,
) -> list[dict]:
    """Return signals created after `since` for replay on WebSocket reconnect."""
    rows = await conn.fetch(SQL_MISSED_SIGNALS, since)
    return [dict(r) for r in rows]
