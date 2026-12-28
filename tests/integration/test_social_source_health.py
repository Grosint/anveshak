"""A social collection cycle records health for the sources it reached.

Before this, a social source stayed ``unverified`` forever: no probe can reach
it, and collection wrote nothing. See docs/source_health_plan.md, Phase 2.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from anveshak.social.adapters.base import AdapterRateLimitError, RawItem

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


class _Adapter:
    """Yields one item for each handle in `yields`, then optionally raises."""

    adapter_id = "reddit-health-test"
    platform = "reddit"
    registers_sources = False

    def __init__(self, yields: list[str], *, then_raise: Exception | None = None) -> None:
        self._yields = yields
        self._then_raise = then_raise

    async def collect(self, keywords, source_handles, topic_id):
        for handle in self._yields:
            assert handle in source_handles
            yield RawItem(
                raw_text=f"Collected post from {handle} about the border {uuid.uuid4().hex}",
                url=f"https://www.reddit.com/{handle}/comments/{uuid.uuid4().hex[:8]}/",
                platform="reddit",
                captured_at=datetime.now(UTC),
                source_handle=handle,
            )
        if self._then_raise is not None:
            raise self._then_raise


async def _sources_on_topic(db_pool, make_source, make_topic, count: int):
    handles = [f"r/health_{uuid.uuid4().hex[:8]}" for _ in range(count)]
    ids = [
        await make_source(name=h, url_or_handle=h, platform="reddit", credibility_score=60.0)
        for h in handles
    ]
    topic_id = await make_topic(name="Integration Test Topic social health", keywords=["border"])
    async with db_pool.acquire() as conn:
        for source_id in ids:
            await conn.execute(
                "INSERT INTO topic_sources (topic_id, source_id) VALUES ($1, $2)",
                topic_id,
                source_id,
            )
    return handles, ids, topic_id


async def _status(db_pool, source_id: str) -> tuple[str, bool]:
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT health_status, last_checked_at FROM sources WHERE id = $1", source_id
        )
    return row["health_status"], row["last_checked_at"] is not None


async def _poll(db_pool, topic_id: str, adapter: _Adapter) -> None:
    from anveshak.social import jobs

    arq_pool = MagicMock()
    arq_pool.enqueue_job = AsyncMock(return_value=MagicMock(job_id="j"))
    with (
        patch.dict(jobs._ADAPTERS, {adapter.adapter_id: adapter}, clear=True),
        patch.dict(jobs._CIRCUIT_BREAKERS, {}, clear=True),
    ):
        await jobs.poll_social_topic({"db_pool": db_pool, "arq_pool": arq_pool}, topic_id)


async def test_a_source_that_gave_items_is_healthy_and_a_quiet_one_is_untouched(
    db_pool, make_source, make_topic
):
    (reached, quiet), (reached_id, quiet_id), topic_id = await _sources_on_topic(
        db_pool, make_source, make_topic, 2
    )

    await _poll(db_pool, topic_id, _Adapter([reached, reached]))

    assert await _status(db_pool, reached_id) == ("healthy", True)
    # Quiet is not broken: a channel with nothing new, or nothing matching the
    # topic's keywords, says nothing about the source.
    assert await _status(db_pool, quiet_id) == ("unverified", False)


async def test_an_adapter_failure_is_not_a_source_failure(db_pool, make_source, make_topic):
    (reached, other), (reached_id, other_id), topic_id = await _sources_on_topic(
        db_pool, make_source, make_topic, 2
    )

    await _poll(
        db_pool,
        topic_id,
        _Adapter([reached], then_raise=AdapterRateLimitError("rate limited")),
    )

    assert await _status(db_pool, reached_id) == ("healthy", True)
    assert await _status(db_pool, other_id) == ("unverified", False)
