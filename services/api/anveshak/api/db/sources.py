"""Source repository — all SQL for the sources domain."""

from __future__ import annotations

import uuid
from typing import Any, Optional

from anveshak.db import DBConnection

# ---------------------------------------------------------------------------
# SQL constants
# ---------------------------------------------------------------------------

SQL_INSERT_SOURCE = """
    INSERT INTO sources (id, name, url_or_handle, platform, credibility_score,
                         auto_score_enabled, is_active, created_at, updated_at, labels, org_id)
    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)
"""

# Every source list returns the same row shape, so the frontend `Source` type
# holds whichever list answered. The shared pieces live here once, so a new
# column cannot reach one list and miss another (#76).
_SOURCE_LIST_COLUMNS = """
    s.id, s.name, s.url_or_handle, s.platform, s.credibility_score, s.is_active,
    s.health_status, s.consecutive_failures, s.health_error, s.last_checked_at,
    COALESCE(tc.topic_links_count, 0) AS topic_links_count,
    COALESCE(wc.report_warning_count, 0) AS report_warning_count
"""

_TOPIC_LINKS_JOIN = """
    LEFT JOIN (
        SELECT source_id, COUNT(*) AS topic_links_count
        FROM topic_sources
        GROUP BY source_id
    ) tc ON tc.source_id = s.id
"""

_ALL_REPORT_WARNINGS_JOIN = """
    LEFT JOIN (
        SELECT source_id, COUNT(*) AS report_warning_count
        FROM report_source_warnings
        GROUP BY source_id
    ) wc ON wc.source_id = s.id
"""

# Sources are global, so a source's warnings span every org that reports on
# it. Count only warnings on reports of the org bound to $1.
_ORG_REPORT_WARNINGS_JOIN = """
    LEFT JOIN (
        SELECT w.source_id, COUNT(*) AS report_warning_count
        FROM report_source_warnings w
        JOIN reports r ON r.id = w.report_id
        JOIN topics t ON t.id = r.topic_id
        WHERE t.org_id = $1
        GROUP BY w.source_id
    ) wc ON wc.source_id = s.id
"""

SQL_LIST_SOURCES = f"""
    SELECT {_SOURCE_LIST_COLUMNS},
           COUNT(*) OVER() AS total
    FROM sources s
    {_TOPIC_LINKS_JOIN}
    {_ALL_REPORT_WARNINGS_JOIN}
    ORDER BY s.credibility_score DESC
    LIMIT $1 OFFSET $2
"""  # nosec B608

SQL_LIST_SOURCES_BY_ORG = f"""
    SELECT {_SOURCE_LIST_COLUMNS},
           COUNT(*) OVER() AS total
    FROM sources s
    JOIN org_sources os ON os.source_id = s.id
    {_TOPIC_LINKS_JOIN}
    {_ORG_REPORT_WARNINGS_JOIN}
    WHERE os.org_id = $1
    ORDER BY s.credibility_score DESC
    LIMIT $2 OFFSET $3
"""  # nosec B608

SQL_CHECK_SOURCE_VISIBILITY = """
    SELECT 1 FROM org_sources WHERE org_id = $1 AND source_id = $2
"""

SQL_GET_SOURCE_SCORE = "SELECT credibility_score FROM sources WHERE id = $1"

SQL_CHECK_SOURCE_EXISTS = "SELECT id FROM sources WHERE id = $1"

SQL_UPDATE_SOURCE_SCORE = "UPDATE sources SET credibility_score=$1, updated_at=$2 WHERE id=$3"

SQL_INSERT_CREDIBILITY_AUDIT = """
    INSERT INTO credibility_audit_log
        (id, source_id, old_score, new_score, reason, changed_by, created_at, labels, org_id)
    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)
"""

SQL_TOGGLE_SOURCE_ACTIVE = "UPDATE sources SET is_active=$1, updated_at=$2 WHERE id=$3"

SQL_GET_AUDIT_LOG = """
    SELECT id, source_id, old_score, new_score, reason, changed_by, created_at
    FROM credibility_audit_log
    WHERE source_id = $1
    ORDER BY created_at DESC
"""

SQL_LIST_SOURCES_BELOW = f"""
    SELECT {_SOURCE_LIST_COLUMNS}
    FROM sources s
    {_TOPIC_LINKS_JOIN}
    {_ALL_REPORT_WARNINGS_JOIN}
    WHERE s.credibility_score < $1
    ORDER BY s.credibility_score ASC
"""  # nosec B608

SQL_LIST_SOURCES_BELOW_BY_ORG = f"""
    SELECT {_SOURCE_LIST_COLUMNS}
    FROM sources s
    JOIN org_sources os ON os.source_id = s.id
    {_TOPIC_LINKS_JOIN}
    {_ORG_REPORT_WARNINGS_JOIN}
    WHERE os.org_id = $1 AND s.credibility_score < $2
    ORDER BY s.credibility_score ASC
"""  # nosec B608

SQL_UPDATE_SOURCE_HEALTH = """
    UPDATE sources
    SET health_status        = $2,
        consecutive_failures = $3,
        health_error         = $4,
        last_checked_at      = $5,
        updated_at           = $5
    WHERE id = $1
"""

SQL_GET_SOURCE_FOR_HEALTH = """
    SELECT id, url_or_handle, platform, health_status, consecutive_failures
    FROM sources WHERE id = $1
"""

SQL_UPDATE_SOURCE_FIELDS = """
    UPDATE sources
    SET name          = COALESCE($2, name),
        url_or_handle = COALESCE($3, url_or_handle),
        updated_at    = $4
    WHERE id = $1
"""

SQL_DELETE_SOURCE = "DELETE FROM sources WHERE id = $1"

SQL_COUNT_CONTENT_ITEMS_FOR_SOURCE = "SELECT COUNT(*) FROM content_items WHERE source_id = $1"

SQL_TOPIC_SOURCES = """
    SELECT
        s.id,
        s.name,
        s.url_or_handle,
        s.platform,
        s.credibility_score,
        s.is_active,
        s.health_status,
        ts.added_at,
        COALESCE(ci_counts.item_count, 0) AS item_count
    FROM topic_sources ts
    JOIN sources s ON s.id = ts.source_id
    LEFT JOIN (
        SELECT source_id, COUNT(*) AS item_count
        FROM content_items
        WHERE topic_id = $1
        GROUP BY source_id
    ) ci_counts ON ci_counts.source_id = s.id
    WHERE ts.topic_id = $1
    ORDER BY item_count DESC
"""

SQL_ADD_TOPIC_SOURCE = """
    INSERT INTO topic_sources (topic_id, source_id)
    VALUES ($1, $2)
    ON CONFLICT DO NOTHING
"""

SQL_REMOVE_TOPIC_SOURCE = """
    DELETE FROM topic_sources
    WHERE topic_id = $1 AND source_id = $2
"""

SQL_CHECK_TOPIC_SOURCE = """
    SELECT 1 FROM topic_sources
    WHERE topic_id = $1 AND source_id = $2
"""

SQL_ADD_ORG_SOURCE = """
    INSERT INTO org_sources (org_id, source_id)
    VALUES ($1, $2)
    ON CONFLICT DO NOTHING
"""

# ---------------------------------------------------------------------------
# Repository functions
# ---------------------------------------------------------------------------


async def insert_source(
    conn: DBConnection,
    source_id: str,
    name: str,
    url_or_handle: str,
    platform: str,
    credibility_score: float,
    now: Any,
    labels_json: str,
    *,
    org_id: Optional[str] = None,
) -> None:
    await conn.execute(
        SQL_INSERT_SOURCE,
        source_id,
        name,
        url_or_handle,
        platform,
        credibility_score,
        True,
        True,
        now,
        now,
        labels_json,
        org_id,
    )


async def log_creation_baseline(
    conn: DBConnection,
    source_id: str,
    *,
    neutral_score: float,
    baseline: float,
    reason: str,
    changed_by: str,
    now: Any,
    labels_json: str,
    org_id: Optional[str],
) -> None:
    """Record why a Source was created away from the neutral score (#51).

    Creation is not a change, so rule 8 does not require this. It is written
    anyway: without it the only record of why a Source starts at 68 is a log
    line, and the audit log an analyst opens to answer a challenge would be
    empty for every Source the rubric placed.

    `old_score` is the neutral score the Source would have been created at,
    because that is what the baseline moved it from.

    Caller MUST call this inside an open transaction, alongside the insert.
    """
    await conn.execute(
        SQL_INSERT_CREDIBILITY_AUDIT,
        str(uuid.uuid4()),
        source_id,
        neutral_score,
        baseline,
        reason,
        changed_by,
        now,
        labels_json,
        org_id,
    )


async def list_sources(
    conn: DBConnection,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    rows = await conn.fetch(SQL_LIST_SOURCES, limit, offset)
    total = rows[0]["total"] if rows else 0
    items = [{k: v for k, v in dict(r).items() if k != "total"} for r in rows]
    return items, total


async def list_sources_by_org(
    conn: DBConnection,
    org_id: str,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    """Return sources visible to an organization via org_sources."""
    rows = await conn.fetch(SQL_LIST_SOURCES_BY_ORG, org_id, limit, offset)
    total = rows[0]["total"] if rows else 0
    items = [{k: v for k, v in dict(r).items() if k != "total"} for r in rows]
    return items, total


async def verify_source_access(
    conn: DBConnection,
    source_id: str,
    user: dict,
) -> None:
    """Raise 404 if source is not visible to user's org (unless super-admin)."""
    from ..auth.rbac import get_user_org, is_super_admin

    if is_super_admin(user):
        return
    org_id = get_user_org(user)
    exists = await conn.fetchval(SQL_CHECK_SOURCE_VISIBILITY, org_id, source_id)
    if not exists:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="Source not found")


async def get_source_score(conn: DBConnection, source_id: str) -> float | None:
    row = await conn.fetchrow(SQL_GET_SOURCE_SCORE, source_id)
    return row["credibility_score"] if row else None


async def source_exists(conn: DBConnection, source_id: str) -> bool:
    row = await conn.fetchrow(SQL_CHECK_SOURCE_EXISTS, source_id)
    return row is not None


async def update_credibility(
    conn: DBConnection,
    source_id: str,
    audit_id: str,
    old_score: float,
    new_score: float,
    reason: str,
    changed_by: str,
    now: Any,
    labels_json: str,
    org_id: str | None = None,
) -> None:
    """Atomically update score and write audit log inside caller's transaction."""
    await conn.execute(SQL_UPDATE_SOURCE_SCORE, new_score, now, source_id)
    await conn.execute(
        SQL_INSERT_CREDIBILITY_AUDIT,
        audit_id,
        source_id,
        old_score,
        new_score,
        reason,
        changed_by,
        now,
        labels_json,
        org_id,
    )


async def toggle_source_active(
    conn: DBConnection,
    source_id: str,
    is_active: bool,
    now: Any,
) -> None:
    await conn.execute(SQL_TOGGLE_SOURCE_ACTIVE, is_active, now, source_id)


async def get_audit_log(conn: DBConnection, source_id: str) -> list[dict[str, Any]]:
    rows = await conn.fetch(SQL_GET_AUDIT_LOG, source_id)
    return [dict(r) for r in rows]


async def list_sources_below(conn: DBConnection, threshold: float) -> list[dict[str, Any]]:
    """Return sources with credibility_score < threshold, ascending (worst first)."""
    rows = await conn.fetch(SQL_LIST_SOURCES_BELOW, threshold)
    return [dict(r) for r in rows]


async def list_sources_below_by_org(
    conn: DBConnection,
    org_id: str,
    threshold: float,
) -> list[dict[str, Any]]:
    """Return the org's sources with credibility_score < threshold, worst first."""
    rows = await conn.fetch(SQL_LIST_SOURCES_BELOW_BY_ORG, org_id, threshold)
    return [dict(r) for r in rows]


async def update_source_health(
    conn: DBConnection,
    source_id: str,
    health_status: str,
    consecutive_failures: int,
    health_error: Optional[str],
    now: Any,
) -> None:
    """Write health check result. Called by scraper worker and API check-health endpoint."""
    await conn.execute(
        SQL_UPDATE_SOURCE_HEALTH,
        source_id,
        health_status,
        consecutive_failures,
        health_error,
        now,
    )


async def get_source_for_health(conn: DBConnection, source_id: str) -> dict[str, Any] | None:
    row = await conn.fetchrow(SQL_GET_SOURCE_FOR_HEALTH, source_id)
    return dict(row) if row else None


async def update_source_fields(
    conn: DBConnection,
    source_id: str,
    name: str | None,
    url_or_handle: str | None,
    now: Any,
) -> None:
    """Patch name and/or url_or_handle — None values are left unchanged."""
    await conn.execute(SQL_UPDATE_SOURCE_FIELDS, source_id, name, url_or_handle, now)


async def delete_source(conn: DBConnection, source_id: str) -> None:
    await conn.execute(SQL_DELETE_SOURCE, source_id)


async def count_content_items_for_source(conn: DBConnection, source_id: str) -> int:
    result = await conn.fetchval(SQL_COUNT_CONTENT_ITEMS_FOR_SOURCE, source_id)
    return int(result or 0)


async def list_topic_sources(conn: DBConnection, topic_id: str) -> list[dict[str, Any]]:
    """Return sources assigned to a topic via topic_sources, with item_count."""
    rows = await conn.fetch(SQL_TOPIC_SOURCES, topic_id)
    return [dict(r) for r in rows]


async def add_topic_source(conn: DBConnection, topic_id: str, source_id: str) -> None:
    """Associate a source with a topic."""
    await conn.execute(SQL_ADD_TOPIC_SOURCE, topic_id, source_id)


async def remove_topic_source(conn: DBConnection, topic_id: str, source_id: str) -> None:
    """Remove a source association from a topic."""
    await conn.execute(SQL_REMOVE_TOPIC_SOURCE, topic_id, source_id)


async def topic_source_exists(conn: DBConnection, topic_id: str, source_id: str) -> bool:
    row = await conn.fetchrow(SQL_CHECK_TOPIC_SOURCE, topic_id, source_id)
    return row is not None


async def add_org_source(conn: DBConnection, org_id: str, source_id: str) -> None:
    """Link a source to an organization for visibility."""
    await conn.execute(SQL_ADD_ORG_SOURCE, org_id, source_id)
