"""analyse_content is enqueued at most once per content item while one is pending.

Issue #70: every enqueue site used a random ARQ job id, so the orphan sweep
re-enqueued each new item every 10 minutes for its first hour. With a queue
wait of about 24h, every item was queued up to 7 times and the queue never
drained. A deterministic job id per content item makes ARQ refuse the copy.

pytest.mark.unit - no external dependencies.
"""

from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from anveshak.jobs import (
    ANALYST_QUEUE,
    JOB_ANALYSE_CONTENT,
    analyse_content_job_id,
    enqueue_analyse_content,
)

pytestmark = pytest.mark.unit


def _repo_root() -> Path:
    p = Path(__file__).resolve()
    while not (p / "sdk" / "anveshak").is_dir():
        p = p.parent
    return p


def test_job_id_is_deterministic_per_content_item() -> None:
    assert analyse_content_job_id("ci-1") == analyse_content_job_id("ci-1")
    assert analyse_content_job_id("ci-1") != analyse_content_job_id("ci-2")


async def test_enqueue_passes_deterministic_job_id_and_analyst_queue() -> None:
    pool = AsyncMock()
    pool.enqueue_job = AsyncMock(return_value=object())

    queued = await enqueue_analyse_content(pool, "ci-1")

    assert queued is True
    pool.enqueue_job.assert_awaited_once_with(
        JOB_ANALYSE_CONTENT,
        "ci-1",
        _job_id=analyse_content_job_id("ci-1"),
        _queue_name=ANALYST_QUEUE,
    )


async def test_enqueue_reports_a_job_already_pending() -> None:
    """ARQ returns None when a job with the same id is queued or running."""
    pool = AsyncMock()
    pool.enqueue_job = AsyncMock(return_value=None)

    assert await enqueue_analyse_content(pool, "ci-1") is False


async def test_uuid_content_item_id_gives_same_job_id_as_its_string() -> None:
    """asyncpg returns UUID objects; a script may pass the string form."""
    import uuid

    item = uuid.uuid4()
    assert analyse_content_job_id(item) == analyse_content_job_id(str(item))


def test_no_enqueue_site_bypasses_the_helper() -> None:
    """A raw enqueue_job("analyse_content", ...) gets a random job id again."""
    root = _repo_root()
    raw = re.compile(r"""enqueue_job\(\s*["']analyse_content["']""")
    offenders = []
    for base in ("services", "sdk", "scripts", "benchmark"):
        for path in (root / base).rglob("*.py"):
            if "tests" in path.parts or ".venv" in path.parts:
                continue
            if raw.search(path.read_text(encoding="utf-8")):
                offenders.append(str(path.relative_to(root)))
    assert offenders == [], f"use anveshak.jobs.enqueue_analyse_content: {offenders}"


# ---------------------------------------------------------------------------
# analyse_content skips an item that is already analysed
# ---------------------------------------------------------------------------

_MOD = "anveshak.analyst.jobs"


def _row(already_analysed: bool) -> dict:
    return {
        "id": "ci-1",
        "clean_text": "A long enough article body about the topic under watch.",
        "topic_id": "topic-1",
        "topic_name": "Topic",
        "topic_keywords": ["topic"],
        "topic_relevance_threshold": None,
        "platform": "rss",
        "already_analysed": already_analysed,
    }


def _pool(row: dict, update_status: str = "UPDATE 1"):
    from unittest.mock import MagicMock

    conn = AsyncMock()
    conn.fetchrow = AsyncMock(return_value=row)
    conn.fetch = AsyncMock(return_value=[])
    conn.execute = AsyncMock(return_value=update_status)
    tx = AsyncMock()
    tx.__aenter__ = AsyncMock(return_value=tx)
    tx.__aexit__ = AsyncMock(return_value=False)
    conn.transaction = MagicMock(return_value=tx)
    acq = AsyncMock()
    acq.__aenter__ = AsyncMock(return_value=conn)
    acq.__aexit__ = AsyncMock(return_value=False)
    pool = AsyncMock()
    pool.acquire = MagicMock(return_value=acq)
    return pool, conn


async def test_already_analysed_item_exits_before_any_model_runs() -> None:
    """A duplicate job repeated translation, NER and embedding in full."""
    from unittest.mock import patch

    from anveshak.analyst.jobs import analyse_content

    pool, conn = _pool(_row(already_analysed=True))
    with (
        patch(f"{_MOD}.encode_text") as encode,
        patch(f"{_MOD}.detect_language") as detect,
        patch(f"{_MOD}.analyst_nlp_jobs_total") as jobs_total,
    ):
        await analyse_content({"db_pool": pool}, "ci-1")

    encode.assert_not_called()
    detect.assert_not_called()
    conn.execute.assert_not_awaited()
    jobs_total.labels.assert_called_once_with(status="duplicate")


def test_get_content_reports_whether_the_item_is_analysed() -> None:
    from anveshak.analyst.jobs import SQL_GET_CONTENT

    assert "already_analysed" in SQL_GET_CONTENT
    assert "embedding IS NOT NULL" in SQL_GET_CONTENT


def test_nlp_update_only_writes_an_unanalysed_item() -> None:
    """Two jobs racing on one item must not both write it."""
    from anveshak.analyst.jobs import SQL_UPDATE_CONTENT_NLP

    assert "embedding IS NULL" in SQL_UPDATE_CONTENT_NLP


async def test_losing_a_race_inserts_no_duplicate_entities() -> None:
    """The second writer's UPDATE matches no row; its entities are dropped."""
    from dataclasses import dataclass
    from unittest.mock import patch

    from anveshak.analyst.jobs import SQL_INSERT_ENTITY, analyse_content

    @dataclass
    class _Ent:
        entity_type: str = "ORG"
        entity_text: str = "DRDO"
        confidence: float = 1.0
        language: str = "en"

    pool, conn = _pool(_row(already_analysed=False), update_status="UPDATE 0")
    with (
        patch(f"{_MOD}.is_quality_content", return_value=(True, "passed")),
        patch(f"{_MOD}.detect_language", return_value="en"),
        patch(f"{_MOD}.needs_translation", return_value=False),
        patch(f"{_MOD}.is_model_loaded", return_value=True),
        patch(f"{_MOD}.parse_entities", return_value=[_Ent()]),
        patch(f"{_MOD}.encode_text", return_value=[0.1] * 384),
        patch(f"{_MOD}.build_topic_query_embedding", return_value=[0.2] * 384),
        patch(f"{_MOD}.compute_topic_relevance", return_value=0.5),
        patch(f"{_MOD}.score_against_taxonomy", return_value=None),
        patch(f"{_MOD}.geocode_and_store", new=AsyncMock(return_value=0)),
        patch(f"{_MOD}.check_keyword_alerts", new=AsyncMock()) as alerts,
        patch(f"{_MOD}.analyst_nlp_jobs_total") as jobs_total,
    ):
        await analyse_content({"db_pool": pool}, "ci-1")

    inserted = [c for c in conn.execute.await_args_list if c.args[0] == SQL_INSERT_ENTITY]
    assert inserted == []
    alerts.assert_not_awaited()
    jobs_total.labels.assert_called_once_with(status="duplicate")


# ---------------------------------------------------------------------------
# Cron jobs gated by hour also name a minute
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "module",
    [
        "anveshak.analyst.jobs",
        "anveshak.scraper.jobs",
        "anveshak.social.jobs",
        "anveshak.vision.jobs",
        "anveshak.reporter.worker",
    ],
)
def test_every_cron_names_its_minute(module: str) -> None:
    """arq treats an unset minute as every minute: hour={6} fires 60 times."""
    import importlib

    settings = importlib.import_module(module).WorkerSettings
    unpinned = [c.name for c in getattr(settings, "cron_jobs", []) if c.minute is None]
    assert unpinned == [], f"{module}: cron jobs fire every minute: {unpinned}"


def test_scan_root_holds_the_scanned_trees() -> None:
    """A wrong root scans nothing and the contract above passes vacuously."""
    root = _repo_root()
    for base in ("services", "sdk", "scripts", "benchmark"):
        assert (root / base).is_dir()
