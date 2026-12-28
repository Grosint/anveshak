"""ARQ job definitions — Scraper service (criteria 1.1–1.10, 4.1).

WorkerSettings is the entry point for `arq services.scraper.jobs.WorkerSettings`.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import uuid
from datetime import UTC, datetime
from functools import partial
from html.parser import HTMLParser
from typing import Optional
from urllib.parse import urljoin, urlparse

import arq
import asyncpg
import structlog
from anveshak.logging import configure_logging
from anveshak.tracing import configure_tracing

configure_logging("scraper-worker")
configure_tracing("scraper-worker")
from anveshak.jobs import enqueue_analyse_content
from anveshak.jobs.observer import observe_arq_outcomes
from anveshak.media.downloader import download_media_asset
from anveshak.net.safe_fetch import fetch_text
from anveshak.net.url_safety import validate_external_url
from anveshak.quality import ContentOrigin
from anveshak.source_health import HealthOutcome
from arq import cron
from arq.connections import RedisSettings
from prometheus_client import start_http_server

from .body_gate import REFUSED_FETCH_FAILED, REFUSED_TOO_SHORT, RefusalReason, judge_page_body
from .derive import derive_content
from .fetch import (
    FetchedArticle,
    article_fetch_budget_s,
    body_labels,
    check_robots_allowed,
    create_tor_crawler,
    extract_article_links,
    fetch_article,
    fetch_article_via_tor,
    fetch_html,
    is_pdf_url,
)
from .health import (
    record_source_health,
    run_all_health_checks,
    run_recovery_checks,
    source_page_outcome,
)
from .metrics import REGISTRY as METRICS_REGISTRY
from .metrics import (
    arq_jobs_expired_total,
    arq_jobs_failed_total,
    content_quality_verdicts_total,
    scraper_darkweb_fetch_duration_seconds,
    scraper_fetch_duration_seconds,
    scraper_fetch_errors_total,
    scraper_items_fetched_total,
    scraper_links_discovered,
    scraper_url_seen_skip_total,
)
from .publication_time import publication_time_signal_labels
from .rate_limiter import DomainRateLimiter
from .rss import (
    BODY_SOURCE_LABEL,
    FeedUnreadableError,
    RssItem,
    StoredEntry,
    StoredLookup,
    iter_rss_items,
)
from .settings import interval_cron_schedule, recovery_job_timeout_s, settings

log = structlog.get_logger(__name__)


async def _gated(
    article: FetchedArticle, url: str, *, writer: str, min_chars: int, paywall: bool = True
) -> tuple[Optional[FetchedArticle], Optional[RefusalReason]]:
    """The article with its body as the gate passed it, or (None, reason).

    A refusal is logged with its reason, and the caller stores nothing. The
    gate parses the page's markup, which is adversarial, so it runs off the
    event loop.
    """
    body, reason = await asyncio.to_thread(
        partial(judge_page_body, article, url, min_chars=min_chars, paywall=paywall)
    )
    if body is None:
        log.info("scraper.body_refused", url=url, reason=reason, writer=writer)
        return None, reason
    return dataclasses.replace(article, text=body), None


def _refusal_outcome(reason: Optional[RefusalReason], *, min_chars: int) -> HealthOutcome:
    """The source health a refused page body stands for.

    A page with no text is a source we could not read, which counts toward
    down. A short page or a paywall is a source that answered with something we
    would not store, which does not.
    """
    if reason == REFUSED_FETCH_FAILED or reason is None:
        return HealthOutcome.hard("Page fetch returned no text")
    if reason == REFUSED_TOO_SHORT:
        return HealthOutcome.soft(f"Page body shorter than {min_chars} characters")
    return HealthOutcome.soft("Page is behind a paywall")


def _exception_outcome(exc: BaseException) -> HealthOutcome:
    """A fetch that raised: the source could not be read."""
    if isinstance(exc, asyncio.TimeoutError):
        return HealthOutcome.hard("Fetch timed out")
    return HealthOutcome.hard(f"{type(exc).__name__}: {exc}")


class _SourceHealth:
    """Records one source's health at most once per job.

    A job records as soon as it knows the source was reached, not only at the
    end: reading what a source links or lists can outlast the job's timeout,
    and a contact the timeout cuts short still reached the source. The first
    record wins and later ones are dropped, so one job never writes twice.
    """

    def __init__(self, db_pool: asyncpg.Pool, source: asyncpg.Record, platform: str) -> None:
        self._db_pool = db_pool
        self._source = source
        self._platform = platform
        self._recorded = False

    async def record(self, outcome: HealthOutcome) -> None:
        if self._recorded:
            return
        self._recorded = True
        await record_source_health(self._db_pool, self._source, outcome, platform=self._platform)


# ---------------------------------------------------------------------------
# SQL — module-level constants (testable, consistent with patterns.md)
# ---------------------------------------------------------------------------

SQL_GET_TOPIC = "SELECT id, org_id FROM topics WHERE id = $1"

SQL_GET_WEB_SOURCES = """
    SELECT s.id, s.url_or_handle, s.credibility_score
    FROM sources s
    JOIN topic_sources ts ON ts.source_id = s.id
    WHERE ts.topic_id = $1
      AND s.is_active = TRUE AND s.platform = 'web'
      AND s.health_status != 'down'
"""

SQL_GET_RSS_SOURCES = """
    SELECT s.id, s.url_or_handle, s.credibility_score
    FROM sources s
    JOIN topic_sources ts ON ts.source_id = s.id
    WHERE ts.topic_id = $1
      AND s.is_active = TRUE AND s.platform = 'rss'
      AND s.health_status != 'down'
"""

SQL_INSERT_CONTENT = """
    INSERT INTO content_items (
        id, topic_id, source_id, raw_text, clean_text, language,
        content_hash, url, captured_at, credibility_score_at_capture,
        created_at, updated_at, labels,
        content_quality, quality_gate, quality_ruleset,
        clean_hash, title, org_id, published_at
    )
    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13,
            $14, $15, $16, $17, $18, $19, $20)
    ON CONFLICT(content_hash) DO NOTHING
    RETURNING id
"""

# A feed-summary fallback is skipped when this topic already holds an item for
# the same URL: that item is the full article from an earlier poll, and the
# summary would be a second, shorter copy of the same story. md5(url) first, so
# idx_content_items_topic_url serves it; the full URL is then compared.
SQL_URL_ALREADY_STORED = """
    SELECT EXISTS (
        SELECT 1 FROM content_items
        WHERE topic_id = $1 AND md5(url) = md5($2) AND url = $2
    )
"""

# What a feed already gave a topic, for the feed's entry URLs, one query per
# feed. A poll skips the page fetch for an entry stored with a full body when
# its feed gives no time after last_stored_at. created_at is our own clock, so
# this works for rows stored before the skip.
#
# A full body is a row whose labels say its body came from the page, or one
# at least as long as a feed has to give to carry the whole article ($5,
# rss_feed_full_text_min_chars). Length alone cannot tell a 250-character feed
# teaser from a short real article fetched from its page, so the provenance
# decides. A row stored before body_source was recorded keeps the old test, a
# body of at least rss_full_text_min_chars ($4).
#
# Scoped to the source as well as the topic: another feed listing this URL
# with a long body of its own must not stop this feed's page being read. A row
# the quality gate rated low_quality is no full body, so a stored consent or
# interstitial page does not block the article. URLs are matched through
# md5(url), the column idx_content_items_topic_url indexes, then compared in
# full.
SQL_STORED_RSS_ENTRIES = """
    SELECT url, MAX(created_at) AS last_stored_at,
           BOOL_OR(
               content_quality <> 'low_quality'
               AND (
                   -- Null-safe, so a legacy row gives false and not NULL.
                   labels->>'body_source' IS NOT DISTINCT FROM 'page'
                   OR length(raw_text) >= $5
                   OR (labels->>'body_source' IS NULL AND length(raw_text) >= $4)
               )
           ) AS has_full_body
    FROM content_items
    WHERE topic_id = $1 AND source_id = $2
      AND md5(url) = ANY(ARRAY(SELECT md5(u) FROM unnest($3::text[]) AS u))
      AND url = ANY($3::text[])
    GROUP BY url
"""

SQL_INSERT_MEDIA_ASSET = """
    INSERT INTO media_assets (
        id, content_item_id, asset_type, storage_path, content_hash, labels
    )
    VALUES ($1, $2, $3, $4, $5,
            '{"classification":"OPEN","domain":"vision","owner_org":"anveshak"}'::jsonb)
    ON CONFLICT (content_hash) DO NOTHING
"""

SQL_GET_DARKWEB_SOURCES = """
    SELECT s.id, s.url_or_handle, s.credibility_score
    FROM sources s
    JOIN topic_sources ts ON ts.source_id = s.id
    WHERE ts.topic_id = $1
      AND s.is_active = TRUE AND s.platform = 'darkweb'
      AND s.health_status != 'down'
"""

SQL_GET_MEDIA_ASSET_BY_HASH = "SELECT id FROM media_assets WHERE content_hash = $1"

# jsonb parameters are passed as objects; the pool codec serialises them once
# (ADR 0012).
_LABELS: dict[str, str] = {"classification": "OPEN", "domain": "osint", "owner_org": "anveshak"}
_DARKWEB_LABELS: dict[str, str] = {
    "classification": "RESTRICTED",
    "domain": "darkweb",
    "owner_org": "anveshak",
}


def _content_labels(**derived: str) -> dict[str, str]:
    """The open-source content labels with any derived metadata merged.

    Classification, domain and owner are fixed for this pipeline. Derived keys
    are per item, so they cannot live in a module constant.
    """
    return {**_LABELS, **derived}


_URL_SEEN_PREFIX = "scraper:seen:"


def _url_seen_key(url: str) -> str:
    """Redis key for URL-seen tracking."""
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
    return f"{_URL_SEEN_PREFIX}{digest}"


async def _is_url_seen(redis, url: str) -> bool:
    """Return True if URL was fetched within the TTL window."""
    if not settings.scraper_url_seen_enabled:
        return False
    try:
        result = await redis.get(_url_seen_key(url))
        return result is not None
    except Exception as exc:
        log.warning("scraper.url_seen_check_failed", url=url, error=str(exc))
        return False  # fail open


async def _mark_url_seen(redis, url: str) -> None:
    """Record URL as seen with TTL. Errors are logged and ignored."""
    if not settings.scraper_url_seen_enabled:
        return
    try:
        await redis.set(_url_seen_key(url), "1", ex=settings.scraper_url_seen_ttl_s)
    except Exception as exc:
        log.warning("scraper.url_seen_mark_failed", url=url, error=str(exc))


# ---------------------------------------------------------------------------
# Media URL extraction from HTML (stdlib html.parser — no extra deps)
# ---------------------------------------------------------------------------


class _MediaURLExtractor(HTMLParser):
    """Extract absolute image and video source URLs from raw HTML."""

    def __init__(self, base_url: str) -> None:
        super().__init__()
        self.base_url = base_url
        self.urls: list[str] = []

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag not in {"img", "video", "source"}:
            return
        attrs_dict = dict(attrs)
        raw = attrs_dict.get("src") or attrs_dict.get("data-src") or attrs_dict.get("data-lazy-src")
        if not raw:
            return
        abs_url = urljoin(self.base_url, raw)
        parsed = urlparse(abs_url)
        if parsed.scheme in {"http", "https"} and parsed.netloc:
            self.urls.append(abs_url)


def _extract_media_urls(html: str, base_url: str) -> list[str]:
    extractor = _MediaURLExtractor(base_url)
    extractor.feed(html)
    return extractor.urls[:20]  # cap at 20 media URLs per page


# ---------------------------------------------------------------------------
# ARQ job
# ---------------------------------------------------------------------------


async def scrape_topic(ctx: dict, topic_id: str) -> int:
    """Scrape all active web sources for a topic.

    Criteria 1.1: ARQ function exists.
    Criteria 1.4–1.9: hash, dedup, credibility snapshot, timeout, concurrency,
                       error isolation.
    Criteria 4.1: images on scraped pages downloaded → media_assets rows created.
    Returns the number of new content_items inserted (duplicates excluded).
    """
    db_pool: asyncpg.Pool = ctx["db_pool"]
    redis = ctx["redis"]  # ARQ Redis pool — used to dispatch vision jobs

    async with db_pool.acquire() as conn:
        topic = await conn.fetchrow(SQL_GET_TOPIC, topic_id)
        if not topic:
            log.warning("scraper.topic_not_found", topic_id=topic_id)
            return 0
        sources = await conn.fetch(SQL_GET_WEB_SOURCES, topic_id)

    if not sources:
        log.debug("scraper.no_sources", topic_id=topic_id)
        return 0

    semaphore = asyncio.Semaphore(settings.scraper_concurrency)  # criteria 1.8
    counter: dict[str, int] = {"inserted": 0}
    seen_media_urls: set[str] = set()  # URL-level dedup across pages in this job

    async def _insert_content(
        article: FetchedArticle,
        url: str,
        source_id: str,
        credibility_score: float,
    ) -> Optional[str]:
        """Insert a fetched article, return content_item_id or None if dedup hit.

        The article's declared title is preferred. A title guessed from the
        first line of the body is the fallback, because that line is often a
        menu. Its body_extension is recorded in the labels.
        """
        raw_text = article.text or ""
        derived = derive_content(raw_text, article.title)
        now = datetime.now(UTC)
        async with db_pool.acquire() as conn:
            result = await conn.fetchrow(
                SQL_INSERT_CONTENT,
                str(uuid.uuid4()),
                topic_id,
                source_id,
                raw_text,
                derived.clean_text,
                derived.language,
                derived.content_hash,
                url,
                now,
                credibility_score,
                now,
                now,
                {**_LABELS, **body_labels(article.body_extension, article.body_format)},
                derived.verdict.quality,
                derived.verdict.gate,
                derived.verdict.ruleset,
                derived.clean_hash,
                derived.title,
                topic["org_id"],
                # A crawled web page carries no publication time we can trust,
                # so this stays NULL rather than claiming the crawl date.
                None,
            )
        if result is not None:
            content_item_id = result["id"]
            counter["inserted"] += 1
            content_quality_verdicts_total.labels(
                origin=ContentOrigin.SCRAPED_PAGE, gate=derived.verdict.gate
            ).inc()
            scraper_items_fetched_total.labels(topic_id=topic_id, source_platform="web").inc()
            try:
                await enqueue_analyse_content(redis, content_item_id)
            except Exception as exc:
                log.warning(
                    "scraper.enqueue_analyse_failed",
                    content_item_id=content_item_id,
                    error=str(exc),
                )
            return content_item_id
        return None

    domain_limiter = DomainRateLimiter()

    min_chars = settings.scraper_page_body_min_chars

    async def _scrape_source(source: asyncpg.Record, health: _SourceHealth) -> HealthOutcome:
        """Scrape one source, and say what the contact found."""
        url: str = source["url_or_handle"]
        source_id: str = source["id"]
        cred_score = float(source["credibility_score"])
        try:
            # Enforce robots.txt (criteria 1.11)
            if not await check_robots_allowed(url):
                return HealthOutcome.soft("robots.txt disallows this URL")

            # A PDF registered as a source is the document itself, with no
            # links to follow, so it is read as the article in either mode.
            if settings.scraper_follow_links and not is_pdf_url(url):
                # --- Link-following mode: source page is for discovery only ---
                # Fetch source page HTML once for link extraction (NOT stored as content)
                html = await fetch_html(url)
                if not html:
                    log.info("scraper.source_page_empty", url=url)
                article_links = extract_article_links(html, url) if html else []
                scraper_links_discovered.observe(len(article_links))
                log.debug(
                    "scraper.links_discovered",
                    url=url,
                    count=len(article_links),
                )
                page_outcome = source_page_outcome(html, article_links)
                if page_outcome.status != "healthy":
                    return page_outcome
                # The source page answered, so the source is reachable. A
                # linked article that fails is that article's problem.
                await health.record(HealthOutcome.healthy())
                for link_url in article_links:
                    try:
                        # URL-seen check - skip if already fetched within TTL
                        if await _is_url_seen(redis, link_url):
                            log.debug("scraper.url_seen_skip", url=link_url)
                            scraper_url_seen_skip_total.inc()
                            continue
                        # robots.txt is judged per URL: an allowed section
                        # page can link a path the site disallows.
                        if not await check_robots_allowed(link_url):
                            continue
                        # Per-domain rate limiting
                        await domain_limiter.wait(link_url)
                        link_article = await asyncio.wait_for(
                            fetch_article(link_url),
                            timeout=article_fetch_budget_s(),
                        )
                        accepted, _ = await _gated(
                            link_article,
                            link_url,
                            writer="web",
                            min_chars=min_chars,
                        )
                        if accepted is not None:
                            content_item_id = await _insert_content(
                                accepted,
                                link_url,
                                source_id,
                                cred_score,
                            )
                            await _mark_url_seen(redis, link_url)
                            if content_item_id and _wants_page_media(accepted, link_url):
                                await _download_page_media(
                                    page_url=link_url,
                                    topic_id=topic_id,
                                    content_item_id=content_item_id,
                                    db_pool=db_pool,
                                    redis=redis,
                                    seen_media_urls=seen_media_urls,
                                )
                    except asyncio.TimeoutError:
                        log.debug("scraper.link_timeout", url=link_url)
                    except Exception as exc:
                        log.debug("scraper.link_failed", url=link_url, error=str(exc))
                return HealthOutcome.healthy()

            # --- Direct article mode: source URL IS the content ---
            import time as _time

            _t0 = _time.monotonic()
            article = await asyncio.wait_for(
                fetch_article(url),
                timeout=article_fetch_budget_s(),
            )
            scraper_fetch_duration_seconds.observe(_time.monotonic() - _t0)
            accepted, reason = await _gated(
                article,
                url,
                writer="web",
                min_chars=min_chars,
            )
            if accepted is None:
                return _refusal_outcome(reason, min_chars=min_chars)
        except asyncio.TimeoutError as exc:
            scraper_fetch_errors_total.labels(error_type="TimeoutError").inc()
            log.warning("scraper.source_timeout", url=url)
            return _exception_outcome(exc)
        except Exception as exc:
            scraper_fetch_errors_total.labels(error_type=type(exc).__name__).inc()
            log.warning("scraper.source_failed", url=url, error=str(exc))
            return _exception_outcome(exc)

        # The page was read, so the source is healthy whatever happens next. A
        # failure storing it is ours, not the source's, and must not count
        # toward down or show our database's errors to an analyst.
        try:
            content_item_id = await _insert_content(
                accepted,
                url,
                source_id,
                cred_score,
            )

            # Politeness delay between fetches (criteria 1.11)
            if settings.scraper_default_delay_s > 0:
                await asyncio.sleep(settings.scraper_default_delay_s)

            if content_item_id and _wants_page_media(accepted, url):
                await _download_page_media(
                    page_url=url,
                    topic_id=topic_id,
                    content_item_id=content_item_id,
                    db_pool=db_pool,
                    redis=redis,
                    seen_media_urls=seen_media_urls,
                )
        except Exception as exc:
            log.warning("scraper.store_failed", url=url, error=str(exc))
        return HealthOutcome.healthy()

    async def _process(source: asyncpg.Record) -> None:
        health = _SourceHealth(db_pool, source, "web")
        async with semaphore:
            outcome = await _scrape_source(source, health)
        await health.record(outcome)

    # Each article is fetched in a browser of its own, never one shared across
    # the job. A browser keeps cookies and storage from one page to the next,
    # and a per-session meter, The Hindu's among them, walls every article after
    # the first few. fetch_article falls back to the guarded httpx path when no
    # browser can be started.
    await asyncio.gather(*[_process(s) for s in sources])

    log.info(
        "scraper.job_done",
        topic_id=topic_id,
        total_sources=len(sources),
        inserted=counter["inserted"],
    )
    return counter["inserted"]


async def _store_rss_item(
    db_pool: asyncpg.Pool,
    redis: arq.ArqRedis,
    topic_id: str,
    org_id: str,
    source: asyncpg.Record,
    item: RssItem,
) -> bool:
    """Insert one feed item and queue it for analysis.

    Returns True when a new row was written, False when the item was skipped or
    its content_hash was already stored.
    """
    # The feed's own title first. iter_rss_items has already put the page's
    # headline there when the feed gave none, and a guess from the body comes
    # last.
    derived = derive_content(item.raw_text, item.title)
    now = datetime.now(UTC)

    async with db_pool.acquire() as conn:
        if item.body_is_feed_fallback and await conn.fetchval(
            SQL_URL_ALREADY_STORED, topic_id, item.url
        ):
            log.info(
                "scraper.summary_fallback_skipped",
                topic_id=topic_id,
                url=item.url,
                reason="article fetch failed and the URL is already stored",
            )
            return False
        result = await conn.fetchrow(
            SQL_INSERT_CONTENT,
            str(uuid.uuid4()),
            topic_id,
            source["id"],
            item.raw_text,  # raw_text (preserved as-is)
            derived.clean_text,  # clean_text (cleaned)
            derived.language,  # language - detected at scrape time
            derived.content_hash,
            item.url,
            # captured_at keeps its existing meaning: the feed's date when it
            # gave one, collection time otherwise. published_at stays NULL in
            # the second case rather than claiming today.
            item.published_at or now,
            float(source["credibility_score"]),
            now,  # created_at
            now,  # updated_at
            _content_labels(
                **publication_time_signal_labels(item.published_at_signal),
                **{BODY_SOURCE_LABEL: item.body_source},
                **body_labels(item.body_extension, item.body_format),
            ),
            derived.verdict.quality,
            derived.verdict.gate,
            derived.verdict.ruleset,
            derived.clean_hash,
            derived.title,
            org_id,
            item.published_at,  # published_at - NULL when unknown
        )

    if result is None:
        return False

    rss_item_id = result["id"]
    content_quality_verdicts_total.labels(
        origin=ContentOrigin.SCRAPED_PAGE, gate=derived.verdict.gate
    ).inc()
    scraper_items_fetched_total.labels(topic_id=topic_id, source_platform="rss").inc()
    try:
        await enqueue_analyse_content(redis, rss_item_id)
    except Exception as enq_exc:
        log.warning(
            "rss.enqueue_analyse_failed",
            content_item_id=rss_item_id,
            error=str(enq_exc),
        )
    log.debug(
        "rss.item_inserted",
        topic_id=topic_id,
        url=item.url,
        title=item.title[:60],
    )
    return True


def _stored_rss_lookup(db_pool: asyncpg.Pool, topic_id: str, source_id: str) -> StoredLookup:
    """Build the lookup iter_rss_items calls once per feed, scoped to topic and feed."""

    async def _lookup(urls: list[str]) -> dict[str, StoredEntry]:
        async with db_pool.acquire() as conn:
            rows = await conn.fetch(
                SQL_STORED_RSS_ENTRIES,
                topic_id,
                source_id,
                urls,
                settings.rss_full_text_min_chars,
                settings.rss_feed_full_text_min_chars,
            )
        return {
            row["url"]: StoredEntry(
                last_stored_at=row["last_stored_at"], has_full_body=row["has_full_body"]
            )
            for row in rows
        }

    return _lookup


async def poll_rss_sources(ctx: dict, topic_id: str) -> int:
    """Poll all active RSS sources and ingest new entries for a topic.

    Each feed entry is deduplicated by content_hash (SHA-256 of normalised text).
    Full article text is fetched when the feed body is a teaser
    (< rss_feed_full_text_min_chars).
    Returns the number of new content_items inserted.
    """
    db_pool: asyncpg.Pool = ctx["db_pool"]
    redis = ctx["redis"]  # ARQ Redis pool — enqueue analyse_content

    async with db_pool.acquire() as conn:
        topic = await conn.fetchrow(SQL_GET_TOPIC, topic_id)
        if not topic:
            log.warning("rss.topic_not_found", topic_id=topic_id)
            return 0
        sources = await conn.fetch(SQL_GET_RSS_SOURCES, topic_id)

    if not sources:
        log.debug("rss.no_sources", topic_id=topic_id)
        return 0

    semaphore = asyncio.Semaphore(settings.scraper_concurrency)
    counter: dict[str, int] = {"inserted": 0}
    # One limiter for the whole cycle, so two feeds from the same publisher
    # share its allowance rather than each getting one.
    domain_limiter = DomainRateLimiter()
    skip_unchanged = settings.rss_skip_unchanged_entries
    if not skip_unchanged:
        log.info(
            "rss.skip_unchanged.disabled",
            topic_id=topic_id,
            reason="RSS_SKIP_UNCHANGED_ENTRIES is false, so every entry is read",
        )

    async def _process_feed(source: asyncpg.Record) -> None:
        async with semaphore:
            await _read_feed(source)

    async def _read_feed(source: asyncpg.Record) -> None:
        """Read one feed, store its items, and record what the contact found.

        A feed that parsed is healthy even when it gave no new entries. It is
        recorded at its first item, since resolving the entries can outlast
        the job.
        """
        feed_url: str = source["url_or_handle"]
        health = _SourceHealth(db_pool, source, "rss")

        stored_lookup: Optional[StoredLookup] = (
            _stored_rss_lookup(db_pool, topic_id, source["id"]) if skip_unchanged else None
        )
        try:
            # Each item is stored as soon as it is read, before the next
            # entry is resolved. Resolving one can take a browser fetch, so
            # a job cut short by its timeout keeps everything read so far.
            # aclosing shuts the stream as soon as the loop is left, by an
            # error or a cancel, rather than whenever it is collected.
            async with contextlib.aclosing(
                iter_rss_items(feed_url, limiter=domain_limiter, stored_lookup=stored_lookup)
            ) as stream:
                async for item in stream:
                    await health.record(HealthOutcome.healthy())
                    try:
                        if await _store_rss_item(
                            db_pool, redis, topic_id, topic["org_id"], source, item
                        ):
                            counter["inserted"] += 1
                    except Exception as exc:
                        log.warning("rss.item_failed", url=item.url, error=str(exc))

        except FeedUnreadableError as exc:
            scraper_fetch_errors_total.labels(error_type="FeedUnreadableError").inc()
            log.warning("rss.feed_failed", feed_url=feed_url, error=str(exc))
            await health.record(HealthOutcome.hard(str(exc)))
            return
        except Exception as exc:
            scraper_fetch_errors_total.labels(error_type=type(exc).__name__).inc()
            log.warning("rss.feed_failed", feed_url=feed_url, error=str(exc))
            # After the first item the feed was reached; a later error is the
            # entry's, and the healthy record already made stands.
            await health.record(_exception_outcome(exc))
            return
        await health.record(HealthOutcome.healthy())

    try:
        await asyncio.gather(*[_process_feed(s) for s in sources])
    except asyncio.CancelledError:
        # ARQ cancels the job at its timeout. The rows inserted so far are
        # committed, so say how many before letting the cancel through.
        log.warning(
            "rss.job_cancelled",
            topic_id=topic_id,
            total_feeds=len(sources),
            inserted=counter["inserted"],
            reason="job cancelled, likely by its timeout; inserted rows are kept",
        )
        raise
    log.info(
        "rss.job_done",
        topic_id=topic_id,
        total_feeds=len(sources),
        inserted=counter["inserted"],
    )
    return counter["inserted"]


async def scrape_darkweb_topic(ctx: dict, topic_id: str) -> int:
    """Scrape all active dark web (.onion) sources for a topic via Tor.

    Routes all traffic through the Tor SOCKS5 proxy with DNS leak protection.
    Uses lower concurrency and higher timeouts than clearnet scraping.
    No recursive link following or media download (Phase 1 safety).
    Returns the number of new content_items inserted.
    """
    db_pool: asyncpg.Pool = ctx["db_pool"]
    redis = ctx["redis"]  # ARQ Redis pool — enqueue analyse_content

    async with db_pool.acquire() as conn:
        topic = await conn.fetchrow(SQL_GET_TOPIC, topic_id)
        if not topic:
            log.warning("darkweb.topic_not_found", topic_id=topic_id)
            return 0
        sources = await conn.fetch(SQL_GET_DARKWEB_SOURCES, topic_id)

    if not sources:
        log.debug("darkweb.no_sources", topic_id=topic_id)
        return 0

    # The paywall checks have never been run against stored onion pages, and
    # forum boilerplate ("login to view") may read as a paywall. Until they
    # are measured, an onion body is judged on its length only.
    log.info(
        "feature.disabled",
        feature="darkweb_paywall_gate",
        reason="paywall checks not yet measured against onion pages; length only",
        topic_id=topic_id,
    )

    min_chars = settings.darkweb_page_body_min_chars

    async def _gated_onion(
        article: FetchedArticle, url: str
    ) -> tuple[Optional[FetchedArticle], Optional[RefusalReason]]:
        return await _gated(
            article,
            url,
            writer="darkweb",
            min_chars=min_chars,
            paywall=False,
        )

    semaphore = asyncio.Semaphore(settings.darkweb_concurrency)
    counter: dict[str, int] = {"inserted": 0}

    async def _insert_darkweb_content(
        article: FetchedArticle,
        url: str,
        source_id: str,
        credibility_score: float,
    ) -> Optional[str]:
        """Insert a fetched onion page with RESTRICTED labels.

        Title and body_extension are taken as for a web page.
        """
        raw_text = article.text or ""
        derived = derive_content(raw_text, article.title)
        now = datetime.now(UTC)
        async with db_pool.acquire() as conn:
            result = await conn.fetchrow(
                SQL_INSERT_CONTENT,
                str(uuid.uuid4()),
                topic_id,
                source_id,
                raw_text,
                derived.clean_text,
                derived.language,
                derived.content_hash,
                url,
                now,
                credibility_score,
                now,
                now,
                {**_DARKWEB_LABELS, **body_labels(article.body_extension, article.body_format)},
                derived.verdict.quality,
                derived.verdict.gate,
                derived.verdict.ruleset,
                derived.clean_hash,
                derived.title,
                topic["org_id"],
                # Onion pages carry no reliable publication time.
                None,
            )
        if result is not None:
            content_item_id = result["id"]
            counter["inserted"] += 1
            content_quality_verdicts_total.labels(
                origin=ContentOrigin.SCRAPED_PAGE, gate=derived.verdict.gate
            ).inc()
            scraper_items_fetched_total.labels(topic_id=topic_id, source_platform="darkweb").inc()
            try:
                await enqueue_analyse_content(redis, content_item_id)
            except Exception as exc:
                log.warning(
                    "darkweb.enqueue_analyse_failed",
                    content_item_id=content_item_id,
                    error=str(exc),
                )
            return content_item_id
        return None

    async def _store_onion(source: asyncpg.Record, article: FetchedArticle) -> HealthOutcome:
        url: str = source["url_or_handle"]
        accepted, reason = await _gated_onion(article, url)
        if accepted is None:
            return _refusal_outcome(reason, min_chars=min_chars)
        # The page was read, so the source is healthy. A failure storing it is
        # ours, not the source's, and must not count toward down.
        try:
            await _insert_darkweb_content(
                accepted,
                url,
                source["id"],
                float(source["credibility_score"]),
            )
        except Exception as exc:
            log.warning("darkweb.store_failed", url=url, error=str(exc))
        return HealthOutcome.healthy()

    # The sources whose health this job has recorded. The httpx fallback reads
    # only the rest, so a source the crawler reached is neither fetched nor
    # recorded twice.
    recorded: set[str] = set()

    async def _record(source: asyncpg.Record, outcome: HealthOutcome) -> None:
        recorded.add(source["id"])
        await record_source_health(db_pool, source, outcome, platform="darkweb")

    async def _process_onion(source: asyncpg.Record, crawler, run_cfg) -> None:
        async with semaphore:
            url: str = source["url_or_handle"]
            try:
                import time as _time

                _t0 = _time.monotonic()
                article = await asyncio.wait_for(
                    fetch_article_via_tor(url, crawler, run_cfg),
                    timeout=settings.darkweb_request_timeout_s,
                )
                scraper_darkweb_fetch_duration_seconds.observe(_time.monotonic() - _t0)
                outcome = await _store_onion(source, article)
            except asyncio.TimeoutError as exc:
                scraper_fetch_errors_total.labels(error_type="DarkwebTimeoutError").inc()
                log.warning("darkweb.source_timeout", url=url)
                outcome = _exception_outcome(exc)
            except ValueError as exc:
                # DNS leak prevention — should never happen if sources are validated
                log.error("darkweb.dns_leak_blocked", url=url, error=str(exc))
                outcome = HealthOutcome.hard(str(exc))
            except Exception as exc:
                scraper_fetch_errors_total.labels(error_type=type(exc).__name__).inc()
                log.warning("darkweb.source_failed", url=url, error=str(exc))
                outcome = _exception_outcome(exc)
            await _record(source, outcome)

    try:
        async with create_tor_crawler() as (crawler, run_cfg):
            await asyncio.gather(*[_process_onion(s, crawler, run_cfg) for s in sources])
    except Exception as exc:
        log.error("darkweb.tor_crawler_failed", error=str(exc))
        # Fallback: trafilatura-only via Tor (no browser)
        from .fetch import fetch_article_over_httpx

        async def _fallback(source: asyncpg.Record) -> None:
            async with semaphore:
                url = source["url_or_handle"]
                try:
                    from .fetch import validate_onion_url

                    validate_onion_url(url)
                    article = await fetch_article_over_httpx(
                        url, proxy_url=settings.darkweb_tor_proxy_url
                    )
                    outcome = await _store_onion(source, article)
                except Exception as exc:
                    log.warning("darkweb.fallback_failed", url=url, error=str(exc))
                    outcome = _exception_outcome(exc)
                await _record(source, outcome)

        await asyncio.gather(*[_fallback(s) for s in sources if s["id"] not in recorded])

    log.info(
        "darkweb.job_done",
        topic_id=topic_id,
        total_sources=len(sources),
        inserted=counter["inserted"],
    )
    return counter["inserted"]


def _wants_page_media(article: FetchedArticle, url: str) -> bool:
    """Whether to mine the stored page's markup for images and videos.

    A PDF has no markup to mine, and re-fetching it as a page would download
    the whole document again for nothing, so it is skipped and the skip logged.
    """
    if not settings.media_download_enabled:
        return False
    if article.body_format is not None:
        log.info(
            "scraper.media_skipped",
            url=url,
            reason="body is not a web page",
            body_format=article.body_format,
        )
        return False
    return True


async def _download_page_media(
    page_url: str,
    topic_id: str,
    content_item_id: str,
    db_pool: asyncpg.Pool,
    redis,
    seen_media_urls: set[str] | None = None,
) -> None:
    """Download images/videos linked from a scraped page.

    Criteria 4.1: images from scraped pages saved to media/{topic_id}/{date}/{hash}.ext
    Criteria 4.3–4.4: media_assets rows created with content_hash of raw bytes.
    Errors never propagate — media failure never aborts content ingestion.
    """
    html = await fetch_text(
        page_url,
        timeout=settings.scraper_request_timeout_s,
        headers={"User-Agent": "Mozilla/5.0 (compatible; Anveshak/1.0)"},
        max_redirects=settings.scraper_max_redirects,
    )
    if html is None:
        log.debug("scraper.media_page_fetch_failed", url=page_url)
        return

    media_urls = _extract_media_urls(html, page_url)
    if not media_urls:
        return

    for media_url in media_urls:
        # The written form only. The address is resolved and revalidated on
        # every hop inside the download itself, which is where the request is.
        if not validate_external_url(media_url):
            continue
        if seen_media_urls is not None:
            if media_url in seen_media_urls:
                continue
            seen_media_urls.add(media_url)
        try:
            dl = await download_media_asset(
                url=media_url,
                topic_id=topic_id,
                storage_root=settings.media_storage_root,
                max_size_mb=settings.media_max_size_mb,
                timeout_s=settings.scraper_request_timeout_s,
            )
            if dl is None:
                continue

            # Insert media_assets row — ON CONFLICT(content_hash) DO NOTHING (criteria 4.34)
            async with db_pool.acquire() as conn:
                await conn.execute(
                    SQL_INSERT_MEDIA_ASSET,
                    str(uuid.uuid4()),
                    content_item_id,
                    dl.asset_type,
                    dl.storage_path,
                    dl.content_hash,
                )
                row = await conn.fetchrow(SQL_GET_MEDIA_ASSET_BY_HASH, dl.content_hash)

            if row:
                await redis.enqueue_job("run_vision_analysis", row["id"], _queue_name="arq:vision")
                log.debug(
                    "scraper.vision_dispatched",
                    media_asset_id=row["id"],
                    asset_type=dl.asset_type,
                )

        except Exception as exc:
            log.debug("scraper.media_download_failed", url=media_url, error=str(exc))


# ---------------------------------------------------------------------------
# ARQ worker lifecycle
# ---------------------------------------------------------------------------


async def check_all_source_health(ctx: dict) -> int:
    """Daily probe of every active source no contact has reached recently.

    Scrapes record health themselves, so this reaches the sources they do
    not: ones on no active topic, and ones nothing has reached yet.
    Staggered 1s between checks to avoid hammering. Returns count probed.
    """
    db_pool: asyncpg.Pool = ctx["db_pool"]
    checked = await run_all_health_checks(db_pool)
    log.info("health.daily_check_done", sources_checked=checked)
    return checked


async def check_down_source_health(ctx: dict) -> int:
    """Probe every down source, the only way back for one.

    Scrapes leave a down source out, so without this a short outage would
    hide a source until the daily probe. Returns count probed.
    """
    db_pool: asyncpg.Pool = ctx["db_pool"]
    checked = await run_recovery_checks(db_pool)
    log.info("health.recovery_check_done", sources_checked=checked)
    return checked


async def on_startup(ctx: dict) -> None:
    from anveshak.db import create_db_pool

    ctx["db_pool"] = await create_db_pool(settings.postgres_url)
    # The counters below live in this process, so this process serves them.
    # The scheduler's /metrics is a different process and never sees them (#70).
    start_http_server(settings.metrics_port, registry=METRICS_REGISTRY)
    log.info("scraper_worker.metrics_server_started", port=settings.metrics_port)
    # 8A.19 - expired and failed jobs counted and logged (#70)
    observe_arq_outcomes(
        WorkerSettings.queue_name,
        expired_counter=arq_jobs_expired_total,
        failed_counter=arq_jobs_failed_total,
    )
    log.info("scraper_worker.ready", concurrency=settings.scraper_concurrency)


async def on_shutdown(ctx: dict) -> None:
    await ctx["db_pool"].close()
    log.info("scraper_worker.stopped")


class WorkerSettings:
    """Entry point: arq services.scraper.jobs.WorkerSettings"""

    queue_name = "arq:scraper"  # Isolated queue — avoids cross-worker job theft

    functions = [
        # 8C.5 — scrape_topic: ON CONFLICT DO NOTHING makes it safe to retry
        arq.func(scrape_topic, max_tries=2),
        arq.func(poll_rss_sources, max_tries=2),
        arq.func(scrape_darkweb_topic, max_tries=2),
        arq.func(check_all_source_health, max_tries=1),
        arq.func(check_down_source_health, max_tries=1),
    ]
    cron_jobs = [
        # Daily health check at 02:00 UTC — low traffic window
        cron(check_all_source_health, hour=2, minute=0),
        # Ends before the next run starts, so two runs never probe the same
        # down hosts at once. Down sources go oldest-contact first, so a run
        # cut short leaves the rest to the next one.
        cron(
            check_down_source_health,
            timeout=recovery_job_timeout_s(settings.source_health_recovery_interval_min),
            **interval_cron_schedule(settings.source_health_recovery_interval_min),
        ),
    ]
    on_startup = on_startup
    on_shutdown = on_shutdown
    redis_settings = RedisSettings.from_dsn(settings.redis_url)
    max_jobs = settings.scraper_concurrency
    job_timeout = settings.scraper_job_timeout_s  # default 300s (5 min)
    keep_result = 3600  # 8C.6 — keep results 1h
    # ARQ's default is 3600s, so a wedged worker stays "healthy" for an hour.
    # The container healthcheck reads this key's presence, so the interval is
    # also the detection window for a frozen event loop.
    health_check_interval = 30
