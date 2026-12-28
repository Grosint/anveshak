"""The daily and recovery probes against the real schema (docs/source_health_plan.md, Phase 3).

Scrapes leave a down source out, so the recovery probe is the only way back
for one. The daily probe reaches only the sources no contact has reached
recently. Other tests may leave sources in anveshak_test, so these tests act
only on the sources they made: a probe of anything else is refused.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from tests.helpers.net import rss_feed, serve, serve_feed

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def _rss_source(db_pool, make_source, *, status: str, failures: int, checked: str | None):
    source_id = await make_source(
        name="Probe feed",
        url_or_handle=f"https://probe-feed.example.com/{uuid.uuid4().hex[:8]}.xml",
        platform="rss",
    )
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE sources SET health_status = $2, consecutive_failures = $3, "
            "last_checked_at = CASE WHEN $4::text IS NULL THEN NULL "
            "ELSE NOW() - $4::interval END WHERE id = $1",
            source_id,
            status,
            failures,
            checked,
        )
    return source_id


def _only(mine: set[str]):
    """Probe only this test's sources: the rest belong to someone else."""
    from anveshak.scraper import health

    real = health._probe
    asked: list[str] = []

    async def _probe(url: str, platform: str):
        asked.append(url)
        if url not in mine:
            raise RuntimeError("not this test's source")
        return await real(url, platform)

    return asked, patch.object(health, "_probe", new=_probe)


async def _url(db_pool, source_id: str) -> str:
    async with db_pool.acquire() as conn:
        return await conn.fetchval("SELECT url_or_handle FROM sources WHERE id = $1", source_id)


async def _row(db_pool, source_id: str):
    async with db_pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT health_status, consecutive_failures FROM sources WHERE id = $1", source_id
        )


@pytest.fixture(autouse=True)
def _no_stagger():
    with patch("anveshak.scraper.health.asyncio.sleep", new=AsyncMock()):
        yield


async def test_the_recovery_probe_brings_a_down_source_back(db_pool, make_source):
    from anveshak.scraper.health import run_recovery_checks
    from anveshak.scraper.metrics import scraper_circuit_breaker_total

    down = await _rss_source(db_pool, make_source, status="down", failures=3, checked="2 hours")
    healthy = await _rss_source(db_pool, make_source, status="healthy", failures=0, checked=None)
    mine = {await _url(db_pool, down), await _url(db_pool, healthy)}
    recovered = scraper_circuit_breaker_total.labels(event="recovered")
    before = recovered._value.get()

    asked, only = _only(mine)
    with only, serve_feed(rss_feed()):
        await run_recovery_checks(db_pool)

    assert tuple(await _row(db_pool, down)) == ("healthy", 0)
    assert recovered._value.get() == before + 1
    # Only down sources: a healthy one is the scrapes' to judge.
    assert await _url(db_pool, healthy) not in asked


async def test_the_daily_probe_reaches_only_stale_sources(db_pool, make_source):
    from anveshak.scraper.health import run_all_health_checks
    from anveshak.scraper.settings import settings

    stale_h = settings.source_health_probe_stale_after_h
    never = await _rss_source(db_pool, make_source, status="unverified", failures=0, checked=None)
    stale = await _rss_source(
        db_pool, make_source, status="healthy", failures=0, checked=f"{stale_h + 1} hours"
    )
    fresh = await _rss_source(db_pool, make_source, status="healthy", failures=0, checked="1 hour")
    urls = {sid: await _url(db_pool, sid) for sid in (never, stale, fresh)}

    asked, only = _only(set(urls.values()))
    with only, serve_feed(rss_feed()):
        await run_all_health_checks(db_pool)

    assert urls[never] in asked
    assert urls[stale] in asked
    assert urls[fresh] not in asked
    assert (await _row(db_pool, never))["health_status"] == "healthy"


async def test_the_probe_says_why_it_skips_a_social_source(db_pool, make_source):
    from anveshak.scraper import health

    await make_source(
        name="r/probe", url_or_handle=f"r/probe_{uuid.uuid4().hex[:6]}", platform="reddit"
    )

    log = patch.object(health, "log")
    asked, only = _only(set())
    with log as mock_log, only, serve_feed(b""):
        await health.run_all_health_checks(db_pool)

    skipped = [
        c.kwargs for c in mock_log.info.call_args_list if c.args[0] == "health.probe_unsupported"
    ]
    assert any(s["platform"] == "reddit" and s["reason"] for s in skipped)


async def test_a_failed_probe_counts_toward_down(db_pool, make_source):
    from anveshak.scraper.health import run_recovery_checks

    down = await _rss_source(db_pool, make_source, status="down", failures=3, checked="2 hours")

    def _refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("still down")

    asked, only = _only({await _url(db_pool, down)})
    with only, serve(_refuse):
        await run_recovery_checks(db_pool)

    assert tuple(await _row(db_pool, down)) == ("down", 4)
