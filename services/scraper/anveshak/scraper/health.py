"""Source health probes, and the scraper's writer of source health.

Scrapes record health themselves, through record_source_health. The probes
here reach the sources no scrape does:

- the daily probe, for active sources not contacted for
  source_health_probe_stale_after_h hours;
- the recovery probe, for down sources only, every
  source_health_recovery_interval_min minutes. Scrapes leave a down source
  out, so this probe is the only way back for one.

The transition rules are in anveshak.source_health and nowhere else.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import Any, Literal, Mapping, Optional

import asyncpg
import structlog
from anveshak.net.safe_fetch import FetchResult, fetch
from anveshak.source_health import HealthOutcome, HealthTransition, record_outcome

from .fetch import (
    BROWSER_UA,
    extract_article_links,
    fetch_html,
    fetch_url,
    is_pdf_url,
    proxied_guard,
    validate_onion_url,
)
from .metrics import scraper_circuit_breaker_total
from .settings import settings

log = structlog.get_logger(__name__)

# Which scheduled probe a run is, for its log lines.
ProbeRun = Literal["daily", "recovery"]

# A health probe reads enough of a feed to judge it, not the whole document. The
# host is the one being judged, so its answer is bounded like any other.
_MAX_FEED_BYTES = 8 * 1024 * 1024

# Only patterns that strongly indicate a hard paywall gate — generic nav-bar
# words like "subscribe" cause false positives on almost every news site.
_PAYWALL_PATTERNS = frozenset(
    {
        "paywall",
        "premium content",
        "sign in to read",
        "create an account",
        "subscribers only",
    }
)

# Active sources whose last contact is older than $1 hours, or that nothing has
# reached yet. Every platform, so the probe can say which ones it cannot reach.
SQL_GET_STALE_SOURCES = """
    SELECT id, url_or_handle, platform
    FROM sources
    WHERE is_active = TRUE
      AND (last_checked_at IS NULL
           OR last_checked_at < NOW() - make_interval(hours => $1::int))
    ORDER BY last_checked_at NULLS FIRST
"""

SQL_GET_DOWN_SOURCES = """
    SELECT id, url_or_handle, platform
    FROM sources
    WHERE is_active = TRUE AND health_status = 'down'
    ORDER BY last_checked_at NULLS FIRST
"""


async def check_rss_health(url: str) -> HealthOutcome:
    """Fetch feed XML through the guarded path and verify one entry parses."""
    outcome = await fetch(
        url,
        timeout=15,
        headers={"User-Agent": BROWSER_UA},
        max_redirects=settings.scraper_max_redirects,
        limit=_MAX_FEED_BYTES,
        expect_ok=False,
    )
    if not isinstance(outcome, FetchResult):
        # The reason, not a disjunction: this lands in sources.health_error and
        # an analyst debugging a dead source does not have the worker log.
        return HealthOutcome.hard(outcome.reason)
    result = outcome
    if result.status >= 400:
        return HealthOutcome.hard(f"HTTP {result.status}")

    try:
        import feedparser  # lazy — only imported in scraper worker

        loop = asyncio.get_running_loop()
        feed = await loop.run_in_executor(None, feedparser.parse, result.body)
    except Exception as exc:
        # The parser's message can quote the feed, which its author chose.
        log.warning("health.feed_parse_failed", url=url, error=str(exc))
        return HealthOutcome.hard(f"Feed does not parse ({type(exc).__name__})")

    if not feed.entries:
        return HealthOutcome.hard("Feed reachable but contains no entries")
    return HealthOutcome.healthy()


async def check_darkweb_health(url: str) -> HealthOutcome:
    """Probe a .onion URL via Tor SOCKS5 proxy."""
    try:
        validate_onion_url(url)
    except ValueError as exc:
        return HealthOutcome.hard(str(exc))

    outcome = await fetch(
        url,
        timeout=settings.darkweb_request_timeout_s,
        headers={"User-Agent": BROWSER_UA},
        guard=proxied_guard,
        max_redirects=settings.scraper_max_redirects,
        limit=_MAX_FEED_BYTES,
        expect_ok=False,
        proxy=settings.darkweb_tor_proxy_url,
    )
    if not isinstance(outcome, FetchResult):
        return HealthOutcome.hard(outcome.reason)
    result = outcome
    if result.status >= 400:
        return HealthOutcome.hard(f"HTTP {result.status}")
    body = result.body.decode(result.encoding or "utf-8", errors="replace")
    if len(body) < 50:
        return HealthOutcome.hard(f"Response too short ({len(body)} chars)")
    return HealthOutcome.healthy()


def source_page_outcome(html: Optional[str], article_links: list[str]) -> HealthOutcome:
    """What a link-following scrape found on a source's page.

    In link mode the source URL is a section page read for its links, never
    stored, so it is judged as the scrape uses it: reachable and linking
    articles. One function, so the scrape and the probe that brings a down
    source back cannot disagree about the same page.
    """
    if not html:
        return HealthOutcome.hard("Source page fetch returned no content")
    if not article_links:
        return HealthOutcome.soft("Source page links no articles")
    return HealthOutcome.healthy()


async def check_web_health(url: str) -> HealthOutcome:
    """Judge a web source the way the scrape will use it.

    With scraper_follow_links the source is a section page, judged by
    source_page_outcome. Otherwise the source URL is the article, judged by
    its text: empty is hard, short or paywalled is soft.
    """
    if settings.scraper_follow_links and not is_pdf_url(url):
        try:
            html = await fetch_html(url)
            return source_page_outcome(html, extract_article_links(html, url) if html else [])
        except Exception as exc:
            return HealthOutcome.hard(f"{type(exc).__name__}: {exc}")
    return await _check_article_health(url)


async def _check_article_health(url: str) -> HealthOutcome:
    """Fetch the page and check for paywall indicators or empty content."""
    try:
        text = await fetch_url(url)
        if not text:
            return HealthOutcome.hard("Fetch returned no content - may be blocked or paywalled")
        if len(text) < 200:
            return HealthOutcome.soft(f"Content too short ({len(text)} chars) - possible paywall")
        lower = text.lower()
        for pattern in _PAYWALL_PATTERNS:
            if pattern in lower:
                return HealthOutcome.soft(
                    f"Possible paywall detected: '{pattern}' found in content"
                )
        return HealthOutcome.healthy()
    except Exception as exc:
        return HealthOutcome.hard(str(exc))


async def record_source_health(
    db_pool: asyncpg.Pool,
    source: asyncpg.Record | Mapping[str, Any],
    outcome: HealthOutcome,
    *,
    platform: str,
) -> Optional[HealthTransition]:
    """Record one contact's outcome, and count a trip or a recovery.

    Returns the transition, or None when nothing was written.

    Never raises. Health is enrichment: the scrape that reached the source has
    already stored its content, and a failed health write must not undo that.
    """
    source_id: str = source["id"]
    url: str = source["url_or_handle"]
    try:
        async with db_pool.acquire() as conn:
            transition = await record_outcome(conn, source_id, outcome)
    except Exception as exc:
        log.warning(
            "health.record_failed",
            source_id=source_id,
            platform=platform,
            error=str(exc),
            reason="health is left as it was; the scrape result stands",
        )
        return None
    if transition is None:
        log.info("health.source_vanished", source_id=source_id, platform=platform)
        return None

    if transition.recovered:
        scraper_circuit_breaker_total.labels(event="recovered").inc()
        log.info(
            "health.circuit_breaker_recovered", source_id=source_id, platform=platform, url=url
        )
    elif transition.tripped:
        scraper_circuit_breaker_total.labels(event="tripped").inc()
        log.warning(
            "health.circuit_breaker_tripped",
            source_id=source_id,
            platform=platform,
            url=url,
            consecutive_failures=transition.consecutive_failures,
            error=outcome.error,
        )
    return transition


# The probe for each platform this service reaches with an HTTP request. A
# social source is reached by the social collectors, which record its health
# from collection.
_PROBES: dict[str, Callable[[str], Awaitable[HealthOutcome]]] = {
    "rss": check_rss_health,
    "web": check_web_health,
    "darkweb": check_darkweb_health,
}
PROBED_PLATFORMS = tuple(_PROBES)


async def _probe(url: str, platform: str) -> HealthOutcome:
    return await _PROBES[platform](url)


async def _probe_sources(
    db_pool: asyncpg.Pool, sources: list[asyncpg.Record], *, run: ProbeRun
) -> int:
    """Probe every source this service can reach. Returns the count probed."""
    unreachable = Counter(s["platform"] for s in sources if s["platform"] not in PROBED_PLATFORMS)
    for platform, count in sorted(unreachable.items()):
        log.info(
            "health.probe_unsupported",
            run=run,
            platform=platform,
            sources=count,
            reason="no HTTP probe for this platform; its health comes from collection",
        )

    checked = 0
    for source in sources:
        platform: str = source["platform"]
        if platform not in PROBED_PLATFORMS:
            continue
        try:
            outcome = await _probe(source["url_or_handle"], platform)
        except Exception as exc:
            log.warning("health.check_error", source_id=source["id"], error=str(exc))
            continue
        transition = await record_source_health(db_pool, source, outcome, platform=platform)
        log.info(
            "health.source_checked",
            run=run,
            source_id=source["id"],
            platform=platform,
            status=transition.current if transition else None,
            error=outcome.error,
        )
        checked += 1
        # Stagger checks — one per second to avoid hammering sources
        await asyncio.sleep(1)
    return checked


async def run_all_health_checks(db_pool: asyncpg.Pool) -> int:
    """Probe every active source no contact has reached recently."""
    async with db_pool.acquire() as conn:
        sources = await conn.fetch(
            SQL_GET_STALE_SOURCES, settings.source_health_probe_stale_after_h
        )
    return await _probe_sources(db_pool, list(sources), run="daily")


async def run_recovery_checks(db_pool: asyncpg.Pool) -> int:
    """Probe every down source, so a short outage does not hide it for a day."""
    async with db_pool.acquire() as conn:
        sources = await conn.fetch(SQL_GET_DOWN_SOURCES)
    return await _probe_sources(db_pool, list(sources), run="recovery")
