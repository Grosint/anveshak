# Anveshak — canonical ARQ job name constants + enqueue helper.
# Import these instead of using raw string literals in enqueue_job() calls.

from __future__ import annotations

from typing import Any

# ---------------------------------------------------------------------------
# Job name constants — one source of truth for all ARQ job identifiers
# ---------------------------------------------------------------------------

# M2 — Scraper
JOB_SCRAPE_TOPIC = "scrape_topic"
JOB_BACKFILL_TOPIC = "backfill_topic_job"

# M3 — Social
JOB_POLL_SOCIAL_TOPIC = "poll_social_topic"

# M1/M2 — Analyst
JOB_ANALYSE_CONTENT = "analyse_content"
JOB_TRANSLATE_CHUNK = "translate_chunk"
JOB_GENERATE_CLUSTER_LABEL = "generate_cluster_label"

# M4 — Vision
JOB_RUN_VISION_ANALYSIS = "run_vision_analysis"

# M5 — Reporter
JOB_GENERATE_REPORT = "generate_report"

# Content analysis only. Every other analyst job runs on the control queue,
# so a slow LLM call or a cron cannot hold the slot content analysis needs,
# and Situation binding does not wait behind thousands of items (#70).
ANALYST_QUEUE = "arq:analyst"
ANALYST_CONTROL_QUEUE = "arq:analyst-control"

# ---------------------------------------------------------------------------
# Enqueue helper — thin wrapper so callers don't hold an arq pool reference
# ---------------------------------------------------------------------------


async def enqueue(pool: Any, job_name: str, *args: Any, **kwargs: Any) -> Any:
    """Enqueue an ARQ job and return the job handle.

    Usage:
        from anveshak.jobs import enqueue, JOB_GENERATE_REPORT
        job = await enqueue(arq_pool, JOB_GENERATE_REPORT, report_id)
    """
    return await pool.enqueue_job(job_name, *args, **kwargs)


def analyse_content_job_id(content_item_id: object) -> str:
    """ARQ job id for analysing one content item.

    Deterministic, so ARQ refuses a second analyse_content job for an item
    while the first is queued or running. A random id let the orphan sweep
    queue each item up to seven times (issue #70).
    """
    return f"{JOB_ANALYSE_CONTENT}:{content_item_id}"


async def enqueue_analyse_content(pool: Any, content_item_id: object) -> bool:
    """Enqueue analyse_content for one item, at most once while one is pending.

    Returns True when a job was queued, False when one was already pending.
    Every enqueue site goes through here; a contract test refuses a raw call.
    """
    job = await pool.enqueue_job(
        JOB_ANALYSE_CONTENT,
        content_item_id,
        _job_id=analyse_content_job_id(content_item_id),
        _queue_name=ANALYST_QUEUE,
    )
    return job is not None


def translate_chunk_job_id(content_item_id: object, offset: int) -> str:
    """ARQ job id for translating one item from one source offset.

    Deterministic, so the scheduler's sweep re-enqueueing a lost chunk is
    refused while the chunk is still queued or running.
    """
    return f"{JOB_TRANSLATE_CHUNK}:{content_item_id}:{offset}"


async def enqueue_translate_chunk(pool: Any, content_item_id: object, offset: int) -> bool:
    """Enqueue translate_chunk for one item from one offset, at most once.

    Runs on the content-analysis queue, beside analyse_content, so chunks of
    a long item interleave with new items rather than waiting behind control
    jobs. Returns True when a job was queued, False when one was pending.
    """
    job = await pool.enqueue_job(
        JOB_TRANSLATE_CHUNK,
        content_item_id,
        offset,
        _job_id=translate_chunk_job_id(content_item_id, offset),
        _queue_name=ANALYST_QUEUE,
    )
    return job is not None
