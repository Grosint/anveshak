from pathlib import Path
from typing import Any, Optional

from pydantic import field_validator
from pydantic_settings import BaseSettings


def interval_cron_schedule(interval_min: int) -> dict[str, Any]:
    """ARQ cron arguments that run a job every interval_min minutes.

    ARQ schedules on clock fields, not intervals, so an interval must divide
    an hour or a day evenly. Anything else is refused when settings load,
    rather than run on a schedule nobody asked for.
    """
    if 0 < interval_min < 60 and 60 % interval_min == 0:
        return {"minute": set(range(0, 60, interval_min))}
    if interval_min > 0 and interval_min % 60 == 0 and 24 % (interval_min // 60) == 0:
        return {"hour": set(range(0, 24, interval_min // 60)), "minute": {0}}
    raise ValueError(
        f"SOURCE_HEALTH_RECOVERY_INTERVAL_MIN={interval_min} must divide an hour or a day evenly"
    )


def recovery_job_timeout_s(interval_min: int) -> int:
    """Seconds a recovery probe run may take: a minute short of its interval."""
    return max(interval_min * 60 - 60, 30)


class ScraperSettings(BaseSettings):
    postgres_url: str = "postgresql://anveshak:anveshak@localhost:5433/anveshak"
    redis_url: str = "redis://localhost:6379"

    scraper_default_delay_s: float = 2.0
    scraper_concurrency: int = 5  # criteria 1.8 — asyncio semaphore size
    scraper_request_timeout_s: int = 30  # criteria 1.7 — per-URL fetch timeout
    scraper_poll_interval_s: int = 900  # 15 minutes between polling sweeps
    respect_robots_txt: bool = True
    # A redirect chain is walked hop by hop, each hop revalidated, so this
    # bounds how long an outlet can keep a worker walking before we give up.
    scraper_max_redirects: int = 5
    # Bounds on the text read out of one PDF. A small compressed PDF can
    # inflate to any length of text, so the read stops at whichever is met
    # first. Each bound has its own purpose: pages bound the parse time,
    # characters bound what is stored and analysed.
    scraper_pdf_max_pages: int = 500
    scraper_pdf_max_chars: int = 1_000_000
    # Page-level address guard inside the Crawl4AI browser. Off only where a
    # deployment relies on egress policy instead; see ADR 0005.
    scraper_browser_address_guard: bool = True
    tor_proxy_url: Optional[str] = None  # criteria 1.10 — e.g. socks5://127.0.0.1:9050

    # Dark web (.onion) scraping — routed through Tor SOCKS5 proxy
    darkweb_tor_proxy_url: str = "socks5://tor-proxy:9050"
    darkweb_request_timeout_s: int = 90  # Tor adds latency; 3x the default web timeout
    darkweb_concurrency: int = 2  # lower than web to avoid Tor circuit exhaustion
    darkweb_follow_links: bool = False  # safety — no recursive crawling on .onion
    darkweb_media_download: bool = False  # Phase 1: no media download from .onion sites
    # Shortest onion page body stored, in characters. Lower than the web bar,
    # because a forum post or a market listing is short and still the item.
    # The darkweb writers judge length only; see body_gate.judge_page_body.
    darkweb_page_body_min_chars: int = 100

    # Phase 4: media download settings
    media_storage_root: Path = Path("/app/media")  # shared volume with vision service
    media_max_size_mb: int = 50  # per-file download cap
    media_download_enabled: bool = True  # set False to disable media ingestion

    # Content quality thresholds live in anveshak.quality_settings (ADR 0011).

    # Prometheus metrics HTTP server port (8A.17)
    metrics_port: int = 8001  # matches SCRAPER_PORT in compose.yml

    # ARQ job timeout. Each article is a fetch_article, which may take
    # article_fetch_budget_s: a browser start, a page, and the httpx fallback.
    scraper_job_timeout_s: int = 300  # 5 min total budget per scrape job
    # Seconds a fresh Chromium may take to start, on top of the page's own
    # scraper_request_timeout_s. Each article opens a browser of its own.
    scraper_browser_launch_timeout_s: int = 15

    # RSS feed settings
    rss_max_items_per_fetch: int = 20  # cap items per feed per poll cycle
    # Shortest fetched page body accepted as the article. Also the bar a row
    # stored before body_source was recorded has to clear to count as a full
    # body for the skip in docs/adr/0013.
    rss_full_text_min_chars: int = 200
    # Shortest page body the web crawl stores, in characters. Its own setting,
    # not rss_full_text_min_chars: a crawled page has no feed body to beat, and
    # the two bars may need to move apart.
    scraper_page_body_min_chars: int = 200
    # Shortest feed body taken as the whole article. A shorter one is a teaser,
    # so the page is fetched. Distinct from rss_full_text_min_chars: outlets put
    # 200 to 260 characters of teaser in a feed, which clears the fetched-body
    # bar and is still not the article.
    rss_feed_full_text_min_chars: int = 1000
    # Skip the page fetch for an entry this topic already holds with a full body,
    # when the feed gives no time after it was stored. Off reads every entry, as
    # before. See docs/adr/0013.
    rss_skip_unchanged_entries: bool = True

    # Archive Backfill — historic discovery and body fetch (issue #44)
    # Page cap on a feed walk. The backstop, not the stop condition: a walk ends
    # on a repeated page or on reaching the window long before it reaches this.
    archive_backfill_max_feed_pages: int = 40
    # Entries read per archive page. Distinct from rss_max_items_per_fetch,
    # which caps what one live poll cycle should collect.
    archive_backfill_max_items_per_page: int = 100
    # Bounds an operator-run Backfill, which takes hours at the per-domain gap.
    # An ARQ job wrapping this needs its own timeout; scraper_job_timeout_s is
    # 300 seconds and would expire long before this number is reached.
    archive_backfill_max_urls_per_outlet: int = 5000
    # Shortest body accepted as an article. Distinct from
    # rss_feed_full_text_min_chars, which decides whether a feed body needs a fetch.
    archive_backfill_body_min_chars: int = 200
    # Archive rehydration when the publisher returns a client error.
    archive_backfill_enabled: bool = True
    archive_backfill_cdx_url: str = "https://web.archive.org/cdx/search/cdx"
    archive_backfill_base_url: str = "https://web.archive.org/web"
    # Gap that separates a feed's real publication run from its evergreen items.
    archive_backfill_feed_depth_max_gap_days: int = 30

    # Recursive scraping — follow article links from fetched pages
    scraper_follow_links: bool = True  # enable depth-1 link following
    scraper_max_links_per_page: int = 100  # cap followed links per source page
    scraper_follow_same_domain: bool = True  # only follow same-domain links

    # Per-domain politeness delay — prevents WAF/rate-limit blocks
    scraper_per_domain_delay_s: float = 1.5  # min gap between requests to same domain
    scraper_per_domain_jitter_s: float = 0.5  # ± random jitter added to delay

    # URL-level visited tracking via Redis — avoids re-fetching same articles
    scraper_url_seen_ttl_s: int = 86400  # 24 hours
    scraper_url_seen_enabled: bool = True  # set False to disable URL dedup

    # Source health probes (docs/source_health_plan.md). Scrapes record health
    # themselves; the probes reach the sources no scrape does.
    # Minutes between probes of down sources. Scrapes leave a down source out,
    # so this probe is the only way back, and its interval is the longest a
    # short outage hides a source. Must divide an hour or a day evenly, since
    # it becomes a cron schedule.
    source_health_recovery_interval_min: int = 60
    # Hours since its last contact after which the daily probe reaches a
    # source. Under 24, the probe's own period: the probe writes seconds after
    # 02:00, so at 24 a source it reached yesterday is not yet stale today and
    # would be probed only every other day.
    source_health_probe_stale_after_h: int = 20

    log_level: str = "INFO"
    model_config = {"env_prefix": "", "case_sensitive": False}

    @field_validator("source_health_recovery_interval_min")
    @classmethod
    def _recovery_interval_is_a_clock_schedule(cls, value: int) -> int:
        interval_cron_schedule(value)
        return value


settings = ScraperSettings()
