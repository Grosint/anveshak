"""Issue #70 seams against real Redis and a real ARQ worker.

1. A second analyse_content enqueue for a pending item is refused by ARQ.
2. A job that expires in the queue reaches the observer as a log line and a metric.

Both run on a private queue, so the analyst worker on the dev stack never
takes these jobs.
"""

from __future__ import annotations

import asyncio
import uuid

import anveshak.jobs as jobs
import pytest
from anveshak.jobs.observer import observe_arq_outcomes
from arq import Worker, create_pool
from arq.connections import RedisSettings
from prometheus_client import CollectorRegistry, Counter
from structlog.testing import capture_logs

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

REDIS_URL = "redis://localhost:6379"


@pytest.fixture
def queue() -> str:
    return f"arq:__backlog_test__:{uuid.uuid4().hex}"


@pytest.fixture
async def arq_pool(queue: str):
    try:
        pool = await create_pool(RedisSettings.from_dsn(REDIS_URL))
    except Exception:
        pytest.skip("Redis not available")
    yield pool
    await pool.delete(queue)
    await pool.aclose()


async def test_second_enqueue_for_a_pending_item_is_refused(arq_pool, queue, monkeypatch):
    monkeypatch.setattr(jobs, "ANALYST_QUEUE", queue)
    item = str(uuid.uuid4())
    try:
        assert await jobs.enqueue_analyse_content(arq_pool, item) is True
        assert await jobs.enqueue_analyse_content(arq_pool, item) is False
        assert await arq_pool.zcard(queue) == 1
    finally:
        job_id = jobs.analyse_content_job_id(item)
        await arq_pool.delete(f"arq:job:{job_id}")


async def test_expired_job_is_logged_and_counted(arq_pool, queue):
    async def never_runs(ctx: dict) -> None:  # pragma: no cover - expires first
        raise AssertionError("an expired job must not run")

    await arq_pool.enqueue_job("never_runs", _queue_name=queue, _expires=0.05)
    await asyncio.sleep(0.2)

    registry = CollectorRegistry()
    expired = Counter("arq_jobs_expired_total", "x", ["queue"], registry=registry)
    failed = Counter("arq_jobs_failed_total", "x", ["job_name"], registry=registry)
    observe_arq_outcomes(queue, expired_counter=expired, failed_counter=failed)

    worker = Worker(
        functions=[never_runs],
        queue_name=queue,
        redis_pool=arq_pool,
        burst=True,
        poll_delay=0.01,
        handle_signals=False,
        keep_result=0,
    )
    with capture_logs() as logs:
        await worker.main()

    assert registry.get_sample_value("arq_jobs_expired_total", {"queue": queue}) == 1.0
    assert any(e["event"] == "arq.job_expired" and e["queue"] == queue for e in logs)
