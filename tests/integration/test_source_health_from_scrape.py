"""Scrape outcomes write source health (docs/source_health_plan.md, Phase 0 and 2).

A source that scraped successfully stayed ``unverified`` until the daily probe,
and a social source stayed ``unverified`` forever, because no scrape path wrote
health. These tests run the real jobs against anveshak_test, with the network
answered by an httpx.MockTransport behind the guarded fetch path.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import pytest

from tests.helpers.net import rss_feed, serve_connect_error, serve_feed

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def _rss_source_on_topic(db_pool, make_source, make_topic) -> tuple[str, str]:
    # make_source is requested before make_topic by every test here, so the
    # topic and its content items are torn down before the source.
    source_id = await make_source(
        name="Health feed",
        url_or_handle=f"https://health-feed.example.com/{uuid.uuid4().hex[:8]}.xml",
        platform="rss",
    )
    topic_id = await make_topic(name="Integration Test Topic source health")
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO topic_sources (topic_id, source_id) VALUES ($1, $2)",
            topic_id,
            source_id,
        )
    return source_id, topic_id


async def _health(db_pool, source_id: str):
    async with db_pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT health_status, consecutive_failures, health_error, last_checked_at "
            "FROM sources WHERE id = $1",
            source_id,
        )


async def _a_poll_cycle_passes(db_pool, source_id: str) -> None:
    """Age the last contact past the failure window, as the next cycle would find it."""
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE sources SET last_checked_at = NOW() - interval '15 minutes' WHERE id = $1",
            source_id,
        )


def _ctx(db_pool) -> dict:
    return {"db_pool": db_pool, "redis": AsyncMock()}


async def test_a_feed_that_parses_marks_its_source_healthy(db_pool, make_source, make_topic):
    from anveshak.scraper.jobs import poll_rss_sources

    source_id, topic_id = await _rss_source_on_topic(db_pool, make_source, make_topic)
    assert (await _health(db_pool, source_id))["health_status"] == "unverified"

    with serve_feed(rss_feed()):
        inserted = await poll_rss_sources(_ctx(db_pool), topic_id)

    assert inserted == 1
    row = await _health(db_pool, source_id)
    assert row["health_status"] == "healthy"
    assert row["consecutive_failures"] == 0
    assert row["health_error"] is None
    assert row["last_checked_at"] is not None


async def test_a_feed_with_no_new_entries_is_still_healthy(db_pool, make_source, make_topic):
    from anveshak.scraper.jobs import poll_rss_sources

    source_id, topic_id = await _rss_source_on_topic(db_pool, make_source, make_topic)
    feed = rss_feed()
    with serve_feed(feed):
        await poll_rss_sources(_ctx(db_pool), topic_id)
    first = (await _health(db_pool, source_id))["last_checked_at"]

    with serve_feed(feed):
        inserted = await poll_rss_sources(_ctx(db_pool), topic_id)

    assert inserted == 0
    row = await _health(db_pool, source_id)
    assert row["health_status"] == "healthy"
    assert row["last_checked_at"] > first


async def test_a_feed_that_fails_three_cycles_goes_down(db_pool, make_source, make_topic):
    from anveshak.scraper.jobs import poll_rss_sources

    source_id, topic_id = await _rss_source_on_topic(db_pool, make_source, make_topic)

    statuses = []
    for _ in range(3):
        with serve_connect_error():
            await poll_rss_sources(_ctx(db_pool), topic_id)
        statuses.append((await _health(db_pool, source_id))["health_status"])
        await _a_poll_cycle_passes(db_pool, source_id)

    row = await _health(db_pool, source_id)
    assert statuses == ["degraded", "degraded", "down"]
    assert row["consecutive_failures"] == 3
    assert "connection refused" in row["health_error"]


async def test_a_feed_on_two_topics_loses_one_failure_per_cycle(db_pool, make_source, make_topic):
    """Sources are global: one outage reached by two topic jobs is one failure."""
    from anveshak.scraper.jobs import poll_rss_sources

    source_id, topic_a = await _rss_source_on_topic(db_pool, make_source, make_topic)
    topic_b = await make_topic(name="Integration Test Topic source health second")
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO topic_sources (topic_id, source_id) VALUES ($1, $2)", topic_b, source_id
        )

    with serve_connect_error():
        await poll_rss_sources(_ctx(db_pool), topic_a)
        await poll_rss_sources(_ctx(db_pool), topic_b)

    row = await _health(db_pool, source_id)
    assert (row["health_status"], row["consecutive_failures"]) == ("degraded", 1)
