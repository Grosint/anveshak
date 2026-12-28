"""Report repository — all SQL for the reports domain."""

from __future__ import annotations

from typing import Any

from anveshak.db import DBConnection

# ---------------------------------------------------------------------------
# SQL constants
# ---------------------------------------------------------------------------

SQL_INSERT_REPORT = """
    INSERT INTO reports (
        id, topic_id, report_type, time_window_start, time_window_end,
        credibility_min_filter, tracker_id, created_at, updated_at, labels
    ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $8, $9)
"""

SQL_FETCH_REPORT = """
    SELECT r.*,
        COALESCE(
            json_agg(
                json_build_object(
                    'id', rsw.id,
                    'source_id', rsw.source_id,
                    'source_name', rsw.source_name,
                    'warning_type', rsw.warning_type,
                    'old_score', rsw.old_score,
                    'new_score', rsw.new_score,
                    'created_at', rsw.created_at
                ) ORDER BY rsw.created_at
            ) FILTER (WHERE rsw.id IS NOT NULL),
            '[]'::json
        ) AS source_warnings
    FROM reports r
    LEFT JOIN report_source_warnings rsw ON rsw.report_id = r.id
    WHERE r.id = $1
    GROUP BY r.id
"""

SQL_LIST_TOPIC_REPORTS = """
    SELECT id, topic_id, report_type, generated_at, confidence_score,
           content_item_count, created_at,
           CASE
               WHEN generated_at IS NOT NULL THEN 'complete'
               WHEN generation_error IS NOT NULL THEN 'failed'
               ELSE 'queued'
           END AS generation_status,
           COUNT(*) OVER() AS total
    FROM reports
    WHERE topic_id = $1
    ORDER BY created_at DESC
    LIMIT $2 OFFSET $3
"""

SQL_GET_REPORT_GEOJSON = "SELECT generated_at, geojson FROM reports WHERE id = $1"

# ---------------------------------------------------------------------------
# Repository functions
# ---------------------------------------------------------------------------


async def insert_report(
    conn: DBConnection,
    report_id: str,
    topic_id: str,
    report_type: str,
    time_start: Any,
    time_end: Any,
    credibility_min: float,
    now: Any,
    labels: dict[str, Any],
    *,
    tracker_id: str | None = None,
) -> None:
    await conn.execute(
        SQL_INSERT_REPORT,
        report_id,
        topic_id,
        report_type,
        time_start,
        time_end,
        credibility_min,
        tracker_id,
        now,
        labels,
    )


async def fetch_report(conn: DBConnection, report_id: str) -> dict[str, Any] | None:
    row = await conn.fetchrow(SQL_FETCH_REPORT, report_id)
    return dict(row) if row else None


async def list_topic_reports(
    conn: DBConnection,
    topic_id: str,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    rows = await conn.fetch(SQL_LIST_TOPIC_REPORTS, topic_id, limit, offset)
    total = rows[0]["total"] if rows else 0
    items = [{k: v for k, v in dict(r).items() if k != "total"} for r in rows]
    return items, total


async def get_report_geojson(conn: DBConnection, report_id: str) -> dict[str, Any] | None:
    row = await conn.fetchrow(SQL_GET_REPORT_GEOJSON, report_id)
    return dict(row) if row else None
