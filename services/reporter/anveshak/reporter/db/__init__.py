"""asyncpg-based DB layer for the reporter service."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import asyncpg
import structlog

log = structlog.get_logger(__name__)

# jsonb parameters are passed as objects; the pool codec serialises them once
# (ADR 0012).
_REPORT_LABELS: dict[str, str] = {
    "classification": "OPEN",
    "domain": "report",
    "owner_org": "anveshak",
}

# ---------------------------------------------------------------------------
# SQL constants
# ---------------------------------------------------------------------------
SQL_FETCH_REPORT = """
    SELECT r.*, COALESCE(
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

# The organisation's report audience rides along with the topic (#57), so
# resolving it costs no extra round trip and no extra mock in every test that
# drives generate_report. topics.org_id is NOT NULL, so the LEFT JOIN is
# defensive rather than load-bearing; a NULL audience means the organisation
# states none, which resolves to the configured default. Aliased, because
# t.* would collide silently if topics ever grew a column of the same name.
SQL_FETCH_TOPIC = """
    SELECT t.*, o.report_audience AS org_report_audience
    FROM topics t
    LEFT JOIN organizations o ON o.id = t.org_id
    WHERE t.id = $1
"""

SQL_FETCH_RAG_CHUNKS = """
    SELECT id,
           COALESCE(translated_text, clean_text) AS clean_text,
           credibility_score_at_capture,
           url,
           source_id
    FROM content_items
    WHERE (topic_id = $1
       OR id IN (SELECT content_item_id FROM topic_content_items WHERE topic_id = $1))
      AND embedding IS NOT NULL
      AND translation_pending_from IS NULL
      AND credibility_score_at_capture >= $2
      AND (topic_relevance_score IS NULL OR topic_relevance_score >= $5)
    ORDER BY embedding <-> $3
    LIMIT $4
"""

SQL_FETCH_TRACKER_RAG_CHUNKS = """
    SELECT ci.id,
           COALESCE(ci.translated_text, ci.clean_text) AS clean_text,
           ci.credibility_score_at_capture,
           ci.url,
           ci.source_id
    FROM tracker_content_items tci
    JOIN content_items ci ON ci.id = tci.content_item_id
    WHERE tci.tracker_id = $1
      AND tci.status = 'confirmed'
      AND ci.embedding IS NOT NULL
      AND ci.translation_pending_from IS NULL
      AND ci.credibility_score_at_capture >= $2
    ORDER BY ci.embedding <-> $3
    LIMIT $4
"""

SQL_FETCH_SOURCES_FOR_SNAPSHOT = """
    SELECT id, name, credibility_score
    FROM sources
    WHERE id = ANY($1::text[])
"""

SQL_SET_REPORT_GENERATED = """
    UPDATE reports
    SET content_md = $2,
        confidence_score = $3,
        geojson = $4,
        source_snapshot = $5,
        content_item_count = $6,
        generated_at = $7,
        updated_at = $7
    WHERE id = $1
      AND generated_at IS NULL
"""

SQL_INSERT_SOURCE_WARNING = """
    INSERT INTO report_source_warnings (
        id, report_id, source_id, source_name, warning_type,
        old_score, new_score, created_at, updated_at, labels
    ) VALUES ($1, $2, $3, $4, 'credibility_downgraded', $5, $6, $7, $7, $8)
    ON CONFLICT (report_id, source_id) DO NOTHING
"""

SQL_FETCH_REPORTS_FOR_WARNING_CHECK = """
    SELECT r.id, r.source_snapshot, r.generated_at
    FROM reports r
    WHERE r.generated_at IS NOT NULL
      AND r.generated_at >= NOW() - ($1 || ' days')::interval
"""

SQL_INSERT_REPORT = """
    INSERT INTO reports (
        id, topic_id, report_type, time_window_start, time_window_end,
        credibility_min_filter, created_at, updated_at, labels
    ) VALUES ($1, $2, $3, $4, $5, $6, $7, $7, $8)
"""

SQL_UPDATE_JOB_STATUS = """
    UPDATE analysis_jobs
    SET status = $2,
        error = $3,
        updated_at = NOW()
    WHERE id = $1
"""

SQL_SET_REPORT_FAILED = """
    UPDATE reports
    SET generation_error = $2,
        updated_at       = NOW()
    WHERE id = $1
"""

SQL_LIST_TOPIC_REPORTS = """
    SELECT id, topic_id, report_type, generated_at, confidence_score,
           content_item_count, created_at
    FROM reports
    WHERE topic_id = $1
    ORDER BY created_at DESC
"""

SQL_FETCH_TOPIC_LOCATION_ENTITIES = """
    SELECT DISTINCT ee.entity_text
    FROM extracted_entities ee
    JOIN content_items ci ON ee.content_item_id = ci.id
    WHERE (ci.topic_id = $1
       OR ci.id IN (SELECT content_item_id FROM topic_content_items WHERE topic_id = $1))
      AND ci.translation_pending_from IS NULL
      AND ee.entity_type IN ('GPE', 'LOC', 'FACILITY')
      AND ee.confidence >= 0.8
"""

SQL_FETCH_TOPIC_IDENTIFIERS = """
    SELECT identifier_type, identifier_value, source_count, content_item_count,
           first_seen_at, last_seen_at
    FROM identifier_clusters
    WHERE topic_id = $1
    ORDER BY source_count DESC
    LIMIT $2
"""

SQL_FETCH_TOPIC_TEMPLATE_MATCHES = """
    SELECT ci.labels->>'scam_template' AS template_name,
           st.display AS template_display,
           AVG((ci.labels->>'template_confidence')::float) AS confidence,
           st.severity,
           st.legal_sections,
           COUNT(*) AS match_count
    FROM content_items ci
    JOIN scam_templates st ON st.name = ci.labels->>'scam_template'
    WHERE (ci.topic_id = $1
       OR ci.id IN (SELECT content_item_id FROM topic_content_items WHERE topic_id = $1))
      AND ci.labels->>'scam_template' IS NOT NULL
    GROUP BY ci.labels->>'scam_template', st.display, st.severity, st.legal_sections
    -- Template name breaks the tie. Without it two templates on the same match
    -- count order arbitrarily, and the actions block they produce reorders
    -- between two reports built from identical evidence, which a reader
    -- diffing two immutable snapshots would read as a change.
    ORDER BY COUNT(*) DESC, ci.labels->>'scam_template'
"""


# ---------------------------------------------------------------------------
# Pool management
# ---------------------------------------------------------------------------


async def get_pool(postgres_url: str) -> asyncpg.Pool:
    """Create and return an asyncpg connection pool with JSONB codec."""
    from anveshak.db import create_db_pool

    pool = await create_db_pool(postgres_url)
    log.info("reporter.db_pool_created")
    return pool


# ---------------------------------------------------------------------------
# Query functions
# ---------------------------------------------------------------------------


async def fetch_report(pool: asyncpg.Pool, report_id: str) -> dict[str, Any] | None:
    """Return full report row including aggregated source_warnings, or None."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(SQL_FETCH_REPORT, report_id)
    if row is None:
        return None
    return dict(row)


async def fetch_topic(pool: asyncpg.Pool, topic_id: str) -> dict[str, Any] | None:
    """Return topic row or None."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(SQL_FETCH_TOPIC, topic_id)
    if row is None:
        return None
    return dict(row)


async def fetch_rag_chunks(
    pool: asyncpg.Pool,
    topic_id: str,
    query_embedding: list[float],
    credibility_min: float,
    top_k: int,
    relevance_threshold: float = 0.0,
) -> list[dict[str, Any]]:
    """Return top-k content chunks ordered by vector similarity.

    SQL: SELECT ... WHERE topic_id=$1 AND embedding IS NOT NULL
         AND credibility_score_at_capture >= $2
         AND topic_relevance_score >= $5
         ORDER BY embedding <-> $3 LIMIT $4
    """
    # asyncpg does not natively encode Python lists as pgvector — must stringify.
    vec_str = "[" + ",".join(str(v) for v in query_embedding) + "]"
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            SQL_FETCH_RAG_CHUNKS,
            topic_id,
            credibility_min,
            vec_str,
            top_k,
            relevance_threshold,
        )
    return [dict(r) for r in rows]


async def fetch_tracker_rag_chunks(
    pool: asyncpg.Pool,
    tracker_id: str,
    query_embedding: list[float],
    credibility_min: float,
    top_k: int,
) -> list[dict[str, Any]]:
    """Return top-k confirmed tracker content chunks ordered by vector similarity."""
    vec_str = "[" + ",".join(str(v) for v in query_embedding) + "]"
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            SQL_FETCH_TRACKER_RAG_CHUNKS,
            tracker_id,
            credibility_min,
            vec_str,
            top_k,
        )
    return [dict(r) for r in rows]


async def fetch_sources_for_snapshot(
    pool: asyncpg.Pool,
    source_ids: list[str],
) -> dict[str, dict[str, Any]]:
    """Return {source_id: {name, credibility_score}} for the given IDs."""
    if not source_ids:
        return {}
    async with pool.acquire() as conn:
        rows = await conn.fetch(SQL_FETCH_SOURCES_FOR_SNAPSHOT, source_ids)
    return {
        row["id"]: {"name": row["name"], "credibility_score": row["credibility_score"]}
        for row in rows
    }


async def set_report_generated(
    pool: asyncpg.Pool,
    report_id: str,
    content_md: str,
    confidence_score: float,
    geojson: dict[str, Any],
    source_snapshot: dict[str, Any],
    content_item_count: int,
    now: datetime | None = None,
) -> bool:
    """Set generated_at ONCE via WHERE generated_at IS NULL guard.

    Returns True if the row was updated (first time), False if already generated
    (idempotency — second call is a no-op).

    `now` is the moment the report is generated at, resolved by the caller and
    defaulting to the current time. Architectural rule 4 forbids updating
    generated_at, and this does not: the value is still written once, at
    generation. See ADR 0003.
    """
    now = now if now is not None else datetime.now(UTC)
    async with pool.acquire() as conn:
        result = await conn.execute(
            SQL_SET_REPORT_GENERATED,
            report_id,
            content_md,
            confidence_score,
            geojson,
            source_snapshot,
            content_item_count,
            now,
        )
    # asyncpg returns "UPDATE <n>" as a string
    updated = int(result.split()[-1])
    return updated > 0


async def insert_source_warning(
    pool: asyncpg.Pool,
    report_id: str,
    source_id: str,
    source_name: str,
    old_score: float,
    new_score: float,
) -> None:
    """Insert a credibility downgrade warning for a report source."""
    now = datetime.now(UTC)
    warning_id = str(uuid.uuid4())
    labels = dict(_REPORT_LABELS)
    async with pool.acquire() as conn:
        await conn.execute(
            SQL_INSERT_SOURCE_WARNING,
            warning_id,
            report_id,
            source_id,
            source_name,
            old_score,
            new_score,
            now,
            labels,
        )
    log.info(
        "reporter.source_warning_inserted",
        report_id=report_id,
        source_id=source_id,
        old_score=old_score,
        new_score=new_score,
    )


async def fetch_reports_for_warning_check(
    pool: asyncpg.Pool,
    lookback_days: int,
    batch_size: int = 100,
) -> list[dict[str, Any]]:
    """Return recent generated reports for source-warning sweep.

    Args:
        batch_size: Max reports per batch (default 100). Prevents loading
                    thousands of reports into memory on long-running instances.
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(SQL_FETCH_REPORTS_FOR_WARNING_CHECK, str(lookback_days))
    return [dict(r) for r in rows[:batch_size]]


async def create_report_row(
    pool: asyncpg.Pool,
    report_id: str,
    topic_id: str,
    report_type: str,
    time_window_start: datetime,
    time_window_end: datetime,
    credibility_min: float,
) -> None:
    """Insert a new report row with generated_at=NULL (pending generation)."""
    now = datetime.now(UTC)
    labels = dict(_REPORT_LABELS)
    async with pool.acquire() as conn:
        await conn.execute(
            SQL_INSERT_REPORT,
            report_id,
            topic_id,
            report_type,
            time_window_start,
            time_window_end,
            credibility_min,
            now,
            labels,
        )


async def list_topic_reports(
    pool: asyncpg.Pool,
    topic_id: str,
) -> list[dict[str, Any]]:
    """Return all reports for a topic, newest first."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(SQL_LIST_TOPIC_REPORTS, topic_id)
    return [dict(r) for r in rows]


async def fetch_topic_location_entities(
    pool: asyncpg.Pool,
    topic_id: str,
) -> list[str]:
    """Return distinct location entity names from the analyst NER pipeline.

    Queries extracted_entities for GPE/LOC/FACILITY with confidence >= 0.8.
    These are higher quality than regex extraction since they come from spaCy NER.
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(SQL_FETCH_TOPIC_LOCATION_ENTITIES, topic_id)
    return [row["entity_text"] for row in rows]


async def update_job_status(
    pool: asyncpg.Pool,
    job_id: str,
    status: str,
    error: str | None = None,
) -> None:
    """Update analysis_jobs row status."""
    async with pool.acquire() as conn:
        await conn.execute(SQL_UPDATE_JOB_STATUS, job_id, status, error)


async def set_report_failed(
    pool: asyncpg.Pool,
    report_id: str,
    error_message: str,
) -> None:
    """Write a failure reason into reports.generation_error so the API can surface it immediately."""
    async with pool.acquire() as conn:
        await conn.execute(SQL_SET_REPORT_FAILED, report_id, error_message)
    log.warning("reporter.report_failed", report_id=report_id, error=error_message)


async def fetch_topic_identifiers(
    pool: asyncpg.Pool,
    topic_id: str,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Return top identifiers for a topic from identifier_clusters, sorted by source_count DESC."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(SQL_FETCH_TOPIC_IDENTIFIERS, topic_id, limit)
    return [dict(r) for r in rows]


async def fetch_topic_template_matches(
    pool: asyncpg.Pool,
    topic_id: str,
) -> list[dict[str, Any]]:
    """Return aggregated scam template match data for a topic."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(SQL_FETCH_TOPIC_TEMPLATE_MATCHES, topic_id)
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Data-Driven Report — v2 SQL queries
# ---------------------------------------------------------------------------

SQL_REPORT_TOPIC_STATS = """
    SELECT t.name,
           (SELECT COUNT(*) FROM content_items ci
            WHERE ci.topic_id = t.id
               OR ci.id IN (SELECT content_item_id FROM topic_content_items WHERE topic_id = t.id)
           ) AS content_count,
           (SELECT COUNT(*) FROM topic_sources ts WHERE ts.topic_id = t.id
           ) AS source_count,
           (SELECT COUNT(*) FROM narrative_clusters nc
            WHERE nc.topic_id = t.id AND nc.archived_at IS NULL
           ) AS cluster_count,
           (SELECT COUNT(*) FROM signals sig
            WHERE sig.topic_id = t.id AND sig.status = 'new'
           ) AS signal_count
    FROM topics t
    WHERE t.id = $1
"""

SQL_REPORT_TOPIC_SOURCES = """
    SELECT s.name, s.platform, s.credibility_score,
           COUNT(ci.id) AS item_count
    FROM sources s
    JOIN topic_sources ts ON ts.source_id = s.id
    LEFT JOIN content_items ci ON ci.source_id = s.id
        AND (ci.topic_id = $1
             OR ci.id IN (SELECT content_item_id FROM topic_content_items WHERE topic_id = $1))
    WHERE ts.topic_id = $1
    GROUP BY s.id, s.name, s.platform, s.credibility_score
    ORDER BY item_count DESC
"""

SQL_REPORT_TOPIC_CLUSTERS = """
    SELECT id, label, item_count, independent_source_count, executive_summary, created_at
    FROM narrative_clusters
    WHERE topic_id = $1 AND archived_at IS NULL
    ORDER BY item_count DESC
"""

SQL_REPORT_SIGNALS = """
    SELECT sig.id, sig.description, sig.status, sig.created_at,
           nc.label AS cluster_label
    FROM signals sig
    LEFT JOIN narrative_clusters nc ON nc.id = sig.cluster_id
    WHERE sig.topic_id = $1
    ORDER BY sig.created_at DESC
    LIMIT 50
"""

SQL_REPORT_ENTITIES = """
    SELECT ee.entity_type, ee.entity_text,
           COUNT(*) AS mention_count,
           AVG(ee.confidence) AS avg_confidence
    FROM extracted_entities ee
    JOIN content_items ci ON ee.content_item_id = ci.id
    WHERE (ci.topic_id = $1
       OR ci.id IN (SELECT content_item_id FROM topic_content_items WHERE topic_id = $1))
      AND ee.confidence >= 0.75
      AND ci.translation_pending_from IS NULL
      AND ee.entity_type NOT IN ('CARDINAL', 'ORDINAL', 'QUANTITY', 'DATE', 'TIME', 'PERCENT', 'MONEY')
    GROUP BY ee.entity_type, ee.entity_text
    ORDER BY COUNT(*) DESC
    LIMIT 30
"""

# analyst/jobs.py writes the score as labels.sentiment.compound, a nested
# object, not a flat sentiment_compound key.
SQL_REPORT_SENTIMENT_TREND = """
    SELECT DATE(ci.captured_at) AS date,
           AVG((ci.labels->'sentiment'->>'compound')::float) AS avg_sentiment,
           COUNT(*) AS item_count
    FROM content_items ci
    WHERE (ci.topic_id = $1
       OR ci.id IN (SELECT content_item_id FROM topic_content_items WHERE topic_id = $1))
      AND ci.labels->'sentiment'->>'compound' IS NOT NULL
      AND ci.captured_at >= $2::timestamptz - INTERVAL '30 days'
    GROUP BY DATE(ci.captured_at)
    ORDER BY DATE(ci.captured_at)
"""

SQL_REPORT_KEYWORDS = """
    SELECT kw AS keyword, COUNT(*) AS frequency
    FROM content_items ci,
         jsonb_array_elements_text(ci.labels->'keywords') AS kw
    WHERE (ci.topic_id = $1
       OR ci.id IN (SELECT content_item_id FROM topic_content_items WHERE topic_id = $1))
      AND ci.labels->'keywords' IS NOT NULL
      AND ci.captured_at >= $2::timestamptz - INTERVAL '7 days'
    GROUP BY kw
    ORDER BY COUNT(*) DESC
    LIMIT 20
"""

SQL_REPORT_EVIDENCE_ITEMS = """
    SELECT DISTINCT ON (ci.url)
           ci.title,
           ci.url,
           s.name AS source_name,
           s.platform,
           ci.captured_at,
           ci.credibility_score_at_capture,
           LEFT(COALESCE(ci.translated_text, ci.clean_text), 200) AS snippet
    FROM content_items ci
    LEFT JOIN sources s ON s.id = ci.source_id
    WHERE (ci.topic_id = $1
       OR ci.id IN (SELECT content_item_id FROM topic_content_items WHERE topic_id = $1))
      AND ci.clean_text IS NOT NULL
      AND ci.translation_pending_from IS NULL
    ORDER BY ci.url, ci.captured_at DESC
    LIMIT 50
"""

SQL_REPORT_LANGUAGE_BREAKDOWN = """
    SELECT ci.language, COUNT(*) AS count
    FROM content_items ci
    WHERE (ci.topic_id = $1
       OR ci.id IN (SELECT content_item_id FROM topic_content_items WHERE topic_id = $1))
      AND ci.language IS NOT NULL
    GROUP BY ci.language
    ORDER BY COUNT(*) DESC
"""


# ---------------------------------------------------------------------------
# Data-Driven Report — v2 fetch functions
# ---------------------------------------------------------------------------


async def fetch_report_topic_stats(pool: asyncpg.Pool, topic_id: str) -> dict[str, Any]:
    """Return topic name + aggregate counts for stats boxes."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(SQL_REPORT_TOPIC_STATS, topic_id)
    if row is None:
        return {
            "name": "Unknown",
            "content_count": 0,
            "source_count": 0,
            "cluster_count": 0,
            "signal_count": 0,
        }
    return dict(row)


async def fetch_report_topic_sources(pool: asyncpg.Pool, topic_id: str) -> list[dict[str, Any]]:
    """Return source inventory for report data sheet."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(SQL_REPORT_TOPIC_SOURCES, topic_id)
    return [dict(r) for r in rows]


async def fetch_report_topic_clusters(pool: asyncpg.Pool, topic_id: str) -> list[dict[str, Any]]:
    """Return active narrative clusters."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(SQL_REPORT_TOPIC_CLUSTERS, topic_id)
    return [dict(r) for r in rows]


async def fetch_report_signals(pool: asyncpg.Pool, topic_id: str) -> list[dict[str, Any]]:
    """Return recent signals with cluster labels."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(SQL_REPORT_SIGNALS, topic_id)
    return [dict(r) for r in rows]


async def fetch_report_entities(pool: asyncpg.Pool, topic_id: str) -> list[dict[str, Any]]:
    """Return top entities by mention count."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(SQL_REPORT_ENTITIES, topic_id)
    return [dict(r) for r in rows]


async def fetch_report_sentiment_trend(
    pool: asyncpg.Pool,
    topic_id: str,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Return daily sentiment aggregation for the 30 days before `now`.

    `now` is the moment the report is generated at, defaulting to the current
    time. "Last 30 days" then means 30 days before the report's own date
    rather than 30 days before whenever the query ran. See ADR 0003.
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            SQL_REPORT_SENTIMENT_TREND,
            topic_id,
            now if now is not None else datetime.now(UTC),
        )
    return [dict(r) for r in rows]


async def fetch_report_keywords(
    pool: asyncpg.Pool,
    topic_id: str,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Return trending keywords from the 7 days before `now`, which defaults
    to the current time. See ADR 0003."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            SQL_REPORT_KEYWORDS,
            topic_id,
            now if now is not None else datetime.now(UTC),
        )
    return [dict(r) for r in rows]


async def fetch_report_evidence_items(pool: asyncpg.Pool, topic_id: str) -> list[dict[str, Any]]:
    """Return content items for evidence appendix."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(SQL_REPORT_EVIDENCE_ITEMS, topic_id)
    return [dict(r) for r in rows]


async def fetch_report_language_breakdown(
    pool: asyncpg.Pool, topic_id: str
) -> list[dict[str, Any]]:
    """Return language distribution across topic content."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(SQL_REPORT_LANGUAGE_BREAKDOWN, topic_id)
    return [dict(r) for r in rows]


async def fetch_report_data_bundle(
    pool: asyncpg.Pool,
    topic_id: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Fetch all structured data for a data-driven report.

    Runs all queries concurrently via asyncio.gather for performance.
    Returns dict with keys: topic_stats, sources, clusters, signals,
    entities, sentiment_trend, keywords, evidence_items, language_breakdown.

    `now` anchors the two sections whose windows are relative, so a report
    dated to a past moment describes "the last 7 days" of that moment.
    Bounding the report's whole evidence set to an arbitrary date range is a
    separate capability and is not this parameter.
    """
    import asyncio

    results = await asyncio.gather(
        fetch_report_topic_stats(pool, topic_id),
        fetch_report_topic_sources(pool, topic_id),
        fetch_report_topic_clusters(pool, topic_id),
        fetch_report_signals(pool, topic_id),
        fetch_report_entities(pool, topic_id),
        fetch_report_sentiment_trend(pool, topic_id, now),
        fetch_report_keywords(pool, topic_id, now),
        fetch_report_evidence_items(pool, topic_id),
        fetch_report_language_breakdown(pool, topic_id),
    )

    return {
        "topic_stats": results[0],
        "sources": results[1],
        "clusters": results[2],
        "signals": results[3],
        "entities": results[4],
        "sentiment_trend": results[5],
        "keywords": results[6],
        "evidence_items": results[7],
        "language_breakdown": results[8],
    }


# ---------------------------------------------------------------------------
# Source Assessment — Phase 2
# ---------------------------------------------------------------------------

SQL_FETCH_ASSESSMENT = """
    SELECT * FROM source_assessments WHERE id = $1
"""

SQL_FETCH_SOURCE_INFO = """
    SELECT name, platform, url_or_handle FROM sources WHERE id = $1
"""

SQL_SOURCE_CONTENT_FOR_BRIEF = """
    SELECT id,
           COALESCE(translated_text, clean_text) AS clean_text,
           credibility_score_at_capture,
           url,
           captured_at
    FROM content_items
    WHERE source_id = $2
      AND (topic_id = $1
           OR id IN (SELECT content_item_id FROM topic_content_items WHERE topic_id = $1))
      AND clean_text IS NOT NULL
      AND length(clean_text) > 20
      AND translation_pending_from IS NULL
    ORDER BY captured_at DESC
    LIMIT $3
"""

SQL_SET_ASSESSMENT_BRIEF = """
    UPDATE source_assessments
    SET brief_md = $2,
        confidence_score = $3,
        generated_at = $4,
        updated_at = $4
    WHERE id = $1 AND generated_at IS NULL
"""

SQL_SET_ASSESSMENT_FAILED = """
    UPDATE source_assessments
    SET generation_error = $2,
        updated_at = NOW()
    WHERE id = $1
"""


async def fetch_assessment(pool: asyncpg.Pool, assessment_id: str) -> dict[str, Any] | None:
    """Fetch assessment row for the reporter worker."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(SQL_FETCH_ASSESSMENT, assessment_id)
    return dict(row) if row else None


async def fetch_source_info(pool: asyncpg.Pool, source_id: str) -> dict[str, Any] | None:
    """Fetch source name, platform, url_or_handle for assessment prompt."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(SQL_FETCH_SOURCE_INFO, source_id)
    return dict(row) if row else None


async def fetch_source_content_for_brief(
    pool: asyncpg.Pool,
    topic_id: str,
    source_id: str,
    limit: int = 30,
) -> list[dict[str, Any]]:
    """Fetch content items for a source in a topic, most recent first."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(SQL_SOURCE_CONTENT_FOR_BRIEF, topic_id, source_id, limit)
    return [dict(r) for r in rows]


async def set_assessment_brief(
    pool: asyncpg.Pool,
    assessment_id: str,
    brief_md: str,
    confidence_score: float,
) -> bool:
    """Set brief_md + generated_at ONCE via WHERE generated_at IS NULL guard.

    Returns True if updated, False if already set (idempotency).
    """
    now = datetime.now(UTC)
    async with pool.acquire() as conn:
        result = await conn.execute(
            SQL_SET_ASSESSMENT_BRIEF,
            assessment_id,
            brief_md,
            confidence_score,
            now,
        )
    updated = int(result.split()[-1])
    return updated > 0


async def set_assessment_failed(
    pool: asyncpg.Pool,
    assessment_id: str,
    error_message: str,
) -> None:
    """Write failure reason into source_assessments.generation_error."""
    async with pool.acquire() as conn:
        await conn.execute(SQL_SET_ASSESSMENT_FAILED, assessment_id, error_message)
    log.warning("reporter.assessment_failed", assessment_id=assessment_id, error=error_message)
