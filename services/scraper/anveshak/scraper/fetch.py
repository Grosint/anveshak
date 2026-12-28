"""URL fetch helpers - Crawl4AI fetches, trafilatura extracts (criteria 1.2, 1.3, 1.10).

Crawl4AI renders the page: JavaScript, stealth, Tor, and the browser address
guard of ADR 0005. trafilatura then reads the story out of the HTML the browser
already holds, so extraction costs no second request. Crawl4AI's pruned
markdown is the fallback for pages trafilatura cannot read as an article, and
the guarded httpx path is the fallback when the browser yields nothing.

Crawl4AI's raw_markdown is never stored. It is the whole page as text, and its
menus and footers are what made embeddings encode site layout instead of story.

One browser per article: fetch_article opens a Chromium of its own for each
URL. A browser keeps cookies and storage from one page to the next, and an
outlet's per-session meter counts them. See create_crawler.
"""

from __future__ import annotations

import asyncio
import os
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Final, Literal, Optional
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import structlog
import trafilatura
from anveshak.net.safe_fetch import DEFAULT_MAX_BYTES, Guard, fetch_bytes, fetch_text
from anveshak.net.url_safety import (
    ResolvedTarget,
    resolve_external_target,
    validate_external_url,
)

from .jsonld import collapse_spaces, free_article_body
from .metrics import Extractor, scraper_body_extended_total, scraper_extractor_used_total
from .pdf_extract import fetch_pdf_document
from .settings import settings

log = structlog.get_logger(__name__)

# ---------------------------------------------------------------------------
# robots.txt enforcement — cached per domain, TTL 1 hour
# ---------------------------------------------------------------------------

_robots_cache: dict[str, tuple[RobotFileParser | None, float]] = {}
_ROBOTS_CACHE_TTL = 3600  # 1 hour
# The key is a host named by scraped content, so the number of distinct keys is
# not ours to choose. Oldest entries go first once the cache is full, which
# costs a re-fetch and bounds the worker's memory.
_ROBOTS_CACHE_MAX_ENTRIES = 2048

# One User-Agent for every outbound fetch in this service, so a site sees one
# client rather than three, and a change of story is made in one place.
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

# A fetched document is served by whoever scraped content pointed us at, so its
# size is theirs to choose and ours to bound. Measured after decompression.
_MAX_DOCUMENT_BYTES = DEFAULT_MAX_BYTES

# robots.txt is a rules file, and one this size is not one. It is fetched from a
# host scraped content named, so it is bounded like everything else from there.
_MAX_ROBOTS_BYTES = 1024 * 1024


# ---------------------------------------------------------------------------
# Fetch guards — what each outbound path is allowed to reach
# ---------------------------------------------------------------------------

# A degraded guard says so once per process rather than once per request, which
# would bury the line under the fetch traffic it is describing.
_degradations_logged: set[str] = set()


def _log_degradation_once(reason: str, **fields: object) -> None:
    if reason in _degradations_logged:
        return
    _degradations_logged.add(reason)
    log.info("scraper.fetch_guard_degraded", reason=reason, **fields)


async def proxied_guard(url: str) -> Optional[ResolvedTarget]:
    """Judge a URL fetched through a proxy, which resolves the name itself.

    Nothing is resolved here, deliberately. Resolving a .onion name on this side
    is the DNS leak the Tor path exists to avoid, and resolving a clearnet name
    we are not going to connect to ourselves answers a question about our
    resolver rather than about the proxy's. What is left is the written form,
    plus the rule that a .onion fetch stays on .onion. The address inside the
    deployment is unreachable from the proxy anyway, which is the real control.
    """
    try:
        hostname = urlparse(url).hostname or ""
    except ValueError as exc:
        # "http://[::1/" and friends. A guard that throws is a guard the caller
        # has to defend against; this one refuses instead.
        log.warning("scraper.fetch_refused", url=url[:128], reason=f"unparseable url: {exc}")
        return None
    if hostname.endswith(".onion"):
        try:
            validate_onion_url(url)
        except ValueError as exc:
            log.warning("scraper.fetch_refused", url=url, reason=str(exc))
            return None
        _log_degradation_once("tor resolves the onion name, so no address is pinned")
        return ResolvedTarget(url=url, hostname=hostname, address=None)
    if not validate_external_url(url):
        return None
    _log_degradation_once("proxy resolves the name, so no address is pinned")
    return ResolvedTarget(url=url, hostname=hostname, address=None)


# A page pulls scripts, styles and images from the same few hosts, so a verdict
# is kept per host rather than taken per asset. Bounded, because the hosts are
# named by the page and their number is not ours to choose.
_BROWSER_VERDICT_MAX_ENTRIES = 1024

# Schemes the page answers itself. Nothing leaves the process for these, so
# there is no address to judge and refusing them only breaks inline images.
_INERT_SCHEMES = ("data:", "blob:", "about:", "chrome:", "chrome-extension:")

# Set on a browser context as each part of the address guard attaches to it.
# One mark per part, each set only once that part is in place, so a part that
# failed is attempted again on the context's next page, and a page whose hook
# runs while another page is still installing installs what is missing itself
# rather than navigating before it is in place.
_ROUTE_MARK = "_anveshak_address_guard_route"
_SERVICE_WORKER_MARK = "_anveshak_address_guard_service_workers"
_WEBSOCKET_MARK = "_anveshak_address_guard_websockets"


async def _continue_route(route: Any, url: str) -> None:
    """Let an approved request through, settling the route even if that fails.

    Playwright settles a route only when the call that resolves it succeeds.
    One that raised and was swallowed leaves BrowserContext._on_route waiting on
    a future nothing resolves, reported as "Task was destroyed but it is
    pending!" once collected. fallback() settles it by handing the route to the
    context's next matching handler, and after that to Playwright's default
    continue. Both act on a request already approved here.
    """
    try:
        await route.continue_()
    except Exception as exc:  # page, context or browser closed mid-flight
        log.debug("scraper.browser_route_continue_failed", url=url, error=str(exc))
        try:
            await route.fallback()
        except Exception as fallback_exc:
            log.debug("scraper.browser_route_fallback_failed", url=url, error=str(fallback_exc))


async def _abort_route(route: Any, url: str) -> None:
    """Refuse a request. A failed refusal is never handed back to Playwright.

    fallback() would end in Playwright's default continue, which sends the very
    request refused here. The route is left unsettled instead, and a leaked
    task is the lesser harm. Logged at INFO because the asyncio error it causes
    is otherwise hard to trace back to a refused request.
    """
    try:
        await route.abort()
    except Exception as exc:  # page, context or browser closed mid-flight
        log.info(
            "scraper.browser_route_abort_failed",
            url=url,
            error=str(exc),
            consequence="route left unsettled, a pending-task error from asyncio is expected",
        )


def browser_route_guard(guard: Guard) -> Callable[..., Awaitable[None]]:
    """Return a Playwright route handler that refuses non-external addresses.

    Crawl4AI navigates on its own: it resolves the name, follows the redirect
    and pulls every subresource without the httpx path ever seeing it. This is
    the one place inside the process where those requests can be judged, so the
    same guard the fetch path uses is applied to each of them.

    It narrows rather than closes: Chromium resolves the name again when it
    connects, so a name answering differently the second time is still fetched.
    Egress policy is what closes that. See docs/adr/0005-outbound-fetch-guard.md.
    """
    verdicts: dict[str, bool] = {}

    async def handle(route: Any, request: Any = None) -> None:
        target = request if request is not None else getattr(route, "request", None)
        url = getattr(target, "url", "") or ""
        if url.startswith(_INERT_SCHEMES):
            await _continue_route(route, url)
            return

        try:
            parsed = urlparse(url)
        except ValueError:
            log.warning("scraper.browser_request_blocked", url=url[:128], reason="unparseable url")
            await _abort_route(route, url[:128])
            return
        key = f"{parsed.scheme}://{parsed.netloc}"
        allowed = verdicts.get(key)
        if allowed is None:
            allowed = await guard(url) is not None
            if len(verdicts) >= _BROWSER_VERDICT_MAX_ENTRIES:
                verdicts.clear()
            verdicts[key] = allowed

        if not allowed:
            log.warning("scraper.browser_request_blocked", url=url)
            await _abort_route(route, url)
            return

        await _continue_route(route, url)

    return handle


# Registering a service worker is the one way a page moves its requests out of
# reach of route interception. Removing the entry point is cheaper than chasing
# the requests, and a scraped page has no legitimate use for one.
_BLOCK_SERVICE_WORKERS_JS = (
    "Object.defineProperty(navigator, 'serviceWorker', { get: () => undefined });"
)


def _browser_websocket_guard(guard: Guard) -> Callable[..., Awaitable[None]]:
    """Return a handler that closes a WebSocket to an address the guard refuses."""

    async def handle(ws: Any) -> None:
        url = getattr(ws, "url", "") or ""
        if await guard(url) is not None:
            connect = getattr(ws, "connect_to_server", None)
            if connect is not None:
                connect()
            return
        log.warning("scraper.browser_websocket_blocked", url=url)
        try:
            close = getattr(ws, "close", None)
            if close is not None:
                result = close()
                if hasattr(result, "__await__"):
                    await result
        except Exception as exc:
            log.debug("scraper.browser_websocket_close_failed", url=url, error=str(exc))

    return handle


async def install_browser_address_guard(crawler: Any, guard: Guard) -> bool:
    """Route every browser request through guard. False when it could not be.

    Returning False is not a quiet failure: the deployment is then relying on
    egress policy alone for the browser, and the log line says so.
    """
    if not settings.scraper_browser_address_guard:
        log.info(
            "scraper.browser_address_guard_disabled",
            reason="scraper_browser_address_guard is false, egress policy is the only control",
        )
        return False

    set_hook = getattr(getattr(crawler, "crawler_strategy", None), "set_hook", None)
    if set_hook is None:
        log.warning(
            "scraper.browser_address_guard_unavailable",
            reason="this crawl4ai build exposes no page hook",
        )
        return False

    handler = browser_route_guard(guard)

    async def on_page_context_created(page: Any = None, context: Any = None, **kwargs: Any) -> Any:
        # The context covers every page opened under it, including a popup the
        # page opens itself, which a page-level route would miss.
        target = context if context is not None else page
        if target is None:
            log.warning("scraper.browser_address_guard_not_attached", reason="no page or context")
            return page
        # Crawl4AI reuses a context per config and fires this hook for every
        # page, so unmarked each fetch stacks one more route handler, init
        # script and websocket route on the same context. Crawl4AI marks the
        # context for its own hooks the same way. The marks are compared with
        # "is True" because a mock context answers any attribute truthily.
        if getattr(target, _ROUTE_MARK, False) is not True:
            try:
                await target.route("**/*", handler)
            except Exception as exc:
                log.warning("scraper.browser_address_guard_not_attached", error=str(exc))
                return page
            setattr(target, _ROUTE_MARK, True)

        # A request a service worker makes bypasses route interception entirely,
        # so the page is stopped from registering one. Nothing we collect needs
        # offline caching, and an unrouted request is an unjudged address.
        if getattr(target, _SERVICE_WORKER_MARK, False) is not True:
            try:
                await target.add_init_script(_BLOCK_SERVICE_WORKERS_JS)
            except Exception as exc:
                log.warning("scraper.browser_service_workers_not_blocked", error=str(exc))
            else:
                setattr(target, _SERVICE_WORKER_MARK, True)

        # Route interception does not cover WebSockets either. Where the
        # Playwright build can intercept them, the same guard decides.
        if getattr(target, _WEBSOCKET_MARK, False) is True:
            return page
        route_web_socket = getattr(target, "route_web_socket", None)
        if route_web_socket is None:
            log.info(
                "scraper.browser_websockets_unguarded",
                reason="this playwright build cannot intercept websockets",
            )
            return page
        try:
            await route_web_socket("**/*", _browser_websocket_guard(guard))
        except Exception as exc:
            log.warning("scraper.browser_websockets_unguarded", error=str(exc))
        else:
            setattr(target, _WEBSOCKET_MARK, True)
        return page

    try:
        set_hook("on_page_context_created", on_page_context_created)
    except Exception as exc:
        log.warning("scraper.browser_address_guard_unavailable", error=str(exc))
        return False
    return True


def guard_for(proxy_url: Optional[str]) -> Guard:
    """Return the guard that suits the path: resolved direct, written via proxy."""
    return proxied_guard if proxy_url else resolve_external_target


def _cache_robots(domain: str, entry: tuple[RobotFileParser | None, float]) -> None:
    """Store a robots.txt result, evicting the oldest entry when full."""
    if domain not in _robots_cache and len(_robots_cache) >= _ROBOTS_CACHE_MAX_ENTRIES:
        oldest = min(_robots_cache, key=lambda key: _robots_cache[key][1])
        del _robots_cache[oldest]
        log.debug("scraper.robots_cache_evicted", domain=oldest)
    _robots_cache[domain] = entry


# ---------------------------------------------------------------------------
# PDF URL detection
# ---------------------------------------------------------------------------


def is_pdf_url(url: str) -> bool:
    """Return True if the URL likely points to a PDF file."""
    path = urlparse(url).path.lower()
    return path.endswith(".pdf")


async def _fetch_robots_txt(robots_url: str) -> Optional[str]:
    """Fetch robots.txt through the guarded path. Returns None on failure.

    The host is one scraped content named, so this request is guarded like the
    article fetch it is about to permit. A robots.txt that redirects gets every
    hop validated rather than the first.
    """
    result = await fetch_bytes(
        robots_url,
        timeout=10,
        max_redirects=settings.scraper_max_redirects,
        limit=_MAX_ROBOTS_BYTES,
        expect_ok=False,
    )
    if result is None or result.status != 200:
        return None
    return result.body.decode(result.encoding or "utf-8", errors="replace")


async def check_robots_allowed(url: str) -> bool:
    """Check if URL is allowed by the site's robots.txt.

    Returns True (allow) when:
    - settings.respect_robots_txt is False
    - URL is a .onion address (no robots.txt on dark web)
    - robots.txt cannot be fetched (permissive default)
    - robots.txt allows the path

    Returns False when robots.txt explicitly disallows the path.
    """
    if not settings.respect_robots_txt:
        return True

    parsed = urlparse(url)
    if parsed.netloc.endswith(".onion"):
        return True

    domain = f"{parsed.scheme}://{parsed.netloc}"
    now = time.monotonic()

    # Check cache
    if domain in _robots_cache:
        parser, cached_at = _robots_cache[domain]
        if now - cached_at < _ROBOTS_CACHE_TTL:
            if parser is None:
                return True  # unreachable robots.txt → allow
            return parser.can_fetch("*", url)

    # Fetch and parse robots.txt
    robots_url = f"{domain}/robots.txt"
    content = await _fetch_robots_txt(robots_url)

    if content is None:
        _cache_robots(domain, (None, now))
        log.debug("scraper.robots_unreachable", domain=domain)
        return True

    parser = RobotFileParser()
    parser.parse(content.splitlines())
    _cache_robots(domain, (parser, now))

    allowed = parser.can_fetch("*", url)
    if not allowed:
        log.info("scraper.robots_blocked", url=url, domain=domain)
    return allowed


# ---------------------------------------------------------------------------
# Browser context manager
# ---------------------------------------------------------------------------

# Below this many characters an extractor has not found an article. Live
# blogs, video pages and section fronts land here, and the next extractor in
# line gets the page instead.
_MIN_ARTICLE_CHARS = 50

# What separates a headline from the outlet's name in a <title>, as in
# "Headline - BBC News Hindi" or "Headline | The Hindu".
_TITLE_SITE_SEPARATORS = (" - ", " | ", " \u2013 ", " \u2014 ", " :: ", " \u00b7 ")


def _article_run_config(*, page_timeout_ms: int) -> Any:
    """Return the Crawl4AI run config every article fetch uses.

    It asks Crawl4AI for pruned markdown alongside the raw page. The pruned
    text is the second extractor, read only when trafilatura finds no article
    in the rendered HTML.
    """
    from crawl4ai import CrawlerRunConfig

    try:
        from crawl4ai import DefaultMarkdownGenerator, PruningContentFilter
    except ImportError:
        log.info(
            "scraper.pruned_markdown_unavailable",
            reason="this crawl4ai build has no PruningContentFilter",
        )
        return CrawlerRunConfig(page_timeout=page_timeout_ms)
    return CrawlerRunConfig(
        page_timeout=page_timeout_ms,
        markdown_generator=DefaultMarkdownGenerator(content_filter=PruningContentFilter()),
    )


@asynccontextmanager
async def create_crawler():
    """Create one AsyncWebCrawler and the run config its article fetches use.

    The browser keeps cookies and storage from one page to the next, and an
    outlet's per-session meter counts them: The Hindu walls every free article
    after the second read in one session. So a caller fetching articles opens
    one crawler per article, as fetch_article does, rather than reusing one.

    Usage:
        async with create_crawler() as (crawler, run_cfg):
            article = await fetch_article_with_crawler(url, crawler, run_cfg)
    """
    from crawl4ai import AsyncWebCrawler

    if not os.environ.get("HOME") or os.environ["HOME"] == "/nonexistent":
        # crawl4ai/Playwright needs a writable HOME; container user has none
        os.environ["HOME"] = "/tmp"  # nosec B108

    proxy_kwargs: dict = {}
    if settings.tor_proxy_url:
        proxy_kwargs["proxy"] = settings.tor_proxy_url

    try:
        from crawl4ai import BrowserConfig

        try:
            browser_cfg = BrowserConfig(headless=True, enable_stealth=True, **proxy_kwargs)
        except TypeError:
            browser_cfg = BrowserConfig(headless=True, **proxy_kwargs)
        run_cfg = _article_run_config(page_timeout_ms=settings.scraper_request_timeout_s * 1000)
        async with AsyncWebCrawler(config=browser_cfg) as crawler:
            await install_browser_address_guard(crawler, guard_for(settings.tor_proxy_url))
            yield crawler, run_cfg
    except (ImportError, TypeError):
        async with AsyncWebCrawler(**proxy_kwargs) as crawler:
            await install_browser_address_guard(crawler, guard_for(settings.tor_proxy_url))
            yield crawler, None


# Where part of a stored body came from other than the rendered page, recorded
# in the item's labels under this key beside body_source. Absent when the whole
# body is what the page showed.
BodyExtension = Literal["jsonld_free"]
BODY_EXTENSION_LABEL: Final = "body_extension"
BODY_EXTENSION_JSONLD_FREE: Final[BodyExtension] = "jsonld_free"

# The format of the document a body was read from, when it was not a web page.
# Recorded in the labels so an analyst can tell a PDF-derived item apart.
BodyFormat = Literal["pdf"]
BODY_FORMAT_LABEL: Final = "body_format"
BODY_FORMAT_PDF: Final[BodyFormat] = "pdf"


@dataclass(frozen=True)
class ExtractedArticle:
    """The story read out of one HTML document: its body and its headline.

    Either may be None. A body under the article threshold is still returned,
    and the caller decides whether to try the next extractor.

    body_extension is BODY_EXTENSION_JSONLD_FREE when the end of text is the
    page's free JSON-LD articleBody rather than what the rendered page showed,
    and None when text is all the page showed.
    """

    text: Optional[str]
    title: Optional[str]
    body_extension: Optional[BodyExtension] = None


@dataclass(frozen=True)
class FetchedArticle:
    """An article body together with the document it was extracted from.

    text is the readable body, or None when nothing was extracted.

    html is that same document as served, kept so a caller needing a signal the
    body does not carry reads it from this fetch rather than requesting the page
    a second time. A Publication Time lives in markup - JSON-LD, a meta tag, a
    time element - all of which extraction has already discarded by the time it
    returns text. None means the fetch path surfaced no document, and a caller
    that needs one treats that as a miss rather than as an outlet publishing no
    date.

    title is the headline the page declares in its metadata, or None. It is
    preferred over a title guessed from the first line of the body, because the
    first line of a scraped page is as often a menu label as a headline.

    body_extension is where part of text came from other than the rendered
    page, as ExtractedArticle has it, so the writer records it in the labels.

    body_format is BODY_FORMAT_PDF when text was read out of a PDF, which also
    leaves html None, and None for a web page. The writer records it in the
    labels.
    """

    text: Optional[str]
    html: Optional[str]
    title: Optional[str] = None
    body_extension: Optional[BodyExtension] = None
    body_format: Optional[BodyFormat] = None


# Every label that describes a row's body rather than its source. A rewrite of
# the row drops all of them before merging the new body's own.
BODY_LABEL_KEYS: Final = (BODY_EXTENSION_LABEL, BODY_FORMAT_LABEL)


def body_labels(
    extension: Optional[BodyExtension], body_format: Optional[BodyFormat]
) -> dict[str, str]:
    """The labels a writer records for a body: body_extension when part of it
    came from outside the rendered page, body_format when it was read from a
    PDF. A body that is what a web page showed has neither."""
    labels: dict[str, str] = {}
    if extension is not None:
        labels[BODY_EXTENSION_LABEL] = extension
    if body_format is not None:
        labels[BODY_FORMAT_LABEL] = body_format
    return labels


def _strip_site_name(title: str, sitename: Optional[str]) -> str:
    """Drop a trailing outlet name, as in "Headline - BBC News Hindi"."""
    if not sitename:
        return title
    for separator in _TITLE_SITE_SEPARATORS:
        suffix = f"{separator}{sitename}"
        if title.endswith(suffix) and len(title) > len(suffix):
            return title[: -len(suffix)].strip()
    return title


# The opening of the extracted text, up to this many characters, has to be in
# the JSON-LD body, and to start within the first _MAX_JSONLD_LEAD_CHARS of it,
# which leaves room for a dateline such as "Kathmandu" before the first line.
_JSONLD_OPENING_CHARS = 120
_MAX_JSONLD_LEAD_CHARS = 300
# Each further paragraph has to start within this many characters of where the
# last one ended. Text the page never showed, between two that it did, is a
# caption or an embed the DOM dropped, not up to a page of the article.
_MAX_JSONLD_GAP_CHARS = 200
# How many paragraphs at the end of the extracted text may be missing from the
# JSON-LD body. They are an ad caption or a sign-up line above the wall, not
# article text by the publisher's own account, and are dropped.
_MAX_JSONLD_DROPPED_PARAGRAPHS = 2
# The extracted text that matched has to be at least this long. A dateline or
# a one-line standfirst is too little to show that body is this article.
_MIN_JSONLD_MATCHED_CHARS = 200
# A body that adds less than this is the article already, with a different
# trailer; the extracted text is kept as it is.
_MIN_JSONLD_GAIN_CHARS = 200

JSONLD_NOT_THE_OPENING = "extracted opening not near the start of the JSON-LD body"
JSONLD_NOT_IN_ORDER = "extracted paragraphs do not run on through the JSON-LD body"
JSONLD_TOO_LITTLE_MATCHED = "too little extracted text to match against"
JSONLD_NOTHING_TO_ADD = "JSON-LD body adds too little"


def extend_from_jsonld(text: str, body: str) -> tuple[Optional[str], Optional[str]]:
    """Return (text completed with the rest of body, None), or (None, why not).

    None means text is kept as it is, and the reason is one of the JSONLD_*
    constants.

    body is the page's free JSON-LD articleBody, and is used only where it
    continues text:

    - text's opening is near the start of body, starting at a word;
    - text's paragraphs occur in body in the same order, each close after the
      last, and at least _MIN_JSONLD_MATCHED_CHARS of text matched;
    - matching stops at the first paragraph body does not have, and at most
      _MAX_JSONLD_DROPPED_PARAGRAPHS paragraphs may be left from there, which
      are dropped;
    - what body has after the last matched paragraph is at least
      _MIN_JSONLD_GAIN_CHARS long, and is appended.

    The kept paragraphs keep their breaks, with their whitespace collapsed. The
    appended part is the publisher's single-spaced text, since the JSON-LD
    carries no breaks.
    """
    paragraphs = [collapse_spaces(line) for line in text.split("\n")]
    paragraphs = [p for p in paragraphs if p]
    normalised_body = collapse_spaces(body)
    if not paragraphs or not normalised_body:
        return None, JSONLD_NOT_THE_OPENING

    opening = paragraphs[0][:_JSONLD_OPENING_CHARS]
    cursor = normalised_body.find(opening, 0, _MAX_JSONLD_LEAD_CHARS + len(opening))
    # The opening starts at a word, not inside one: "India" is not in "Indiana".
    if cursor < 0 or (cursor > 0 and normalised_body[cursor - 1].isalnum()):
        return None, JSONLD_NOT_THE_OPENING

    matched = 0
    matched_chars = 0
    for paragraph in paragraphs:
        window_end = cursor + _MAX_JSONLD_GAP_CHARS + len(paragraph)
        position = normalised_body.find(paragraph, cursor, window_end)
        if position < 0:
            break
        cursor = position + len(paragraph)
        matched += 1
        matched_chars += len(paragraph)
    if matched == 0 or len(paragraphs) - matched > _MAX_JSONLD_DROPPED_PARAGRAPHS:
        return None, JSONLD_NOT_IN_ORDER
    if matched_chars < _MIN_JSONLD_MATCHED_CHARS:
        return None, JSONLD_TOO_LITTLE_MATCHED

    remainder = normalised_body[cursor:].strip()
    if len(remainder) < _MIN_JSONLD_GAIN_CHARS:
        return None, JSONLD_NOTHING_TO_ADD
    return "\n".join(paragraphs[:matched]) + "\n" + remainder, None


def _completed_from_jsonld(html: str, url: str, text: str) -> Optional[str]:
    """text completed from the page's free JSON-LD body, or None, with the outcome logged.

    Optional enrichment, so it fails open: any error keeps the text extracted.
    """
    try:
        body = free_article_body(html, url)
        if body is None:
            return None
        extended, reason = extend_from_jsonld(text, body)
    except Exception as exc:
        log.warning("scraper.jsonld_extension_failed", url=url, error=str(exc)[:500])
        return None
    if extended is None:
        if len(body) >= len(collapse_spaces(text)) + _MIN_JSONLD_GAIN_CHARS:
            # A page that used to extend and stopped shows up here.
            log.info(
                "scraper.jsonld_body_not_used",
                url=url,
                reason=reason,
                extracted_chars=len(text),
                jsonld_chars=len(body),
            )
        return None
    log.info(
        "scraper.body_extended_from_jsonld",
        url=url,
        extracted_chars=len(text),
        final_chars=len(extended),
    )
    scraper_body_extended_total.inc()
    return extended


def extract_article(html: str, url: str) -> ExtractedArticle:
    """Read the story and its headline out of an HTML document.

    favor_precision drops the trailers outlets append to the body, such as
    NDTV's "Track Latest News Live on NDTV.com". The document is adversarial
    input, so a parser failure is a missing article rather than an exception.

    trafilatura skips hidden elements, so where a page's script hid the rest
    of the article behind a registration wall, the text stops at the wall.
    When the page declares the article free in its JSON-LD, the rest is read
    from the articleBody there (extend_from_jsonld). A page that declares it
    paid, or says nothing, keeps what the rendered page showed.
    """
    if not html:
        return ExtractedArticle(text=None, title=None)
    try:
        text = trafilatura.extract(
            html,
            url=url,
            favor_precision=True,
            include_comments=False,
            include_tables=True,
        )
    except Exception as exc:
        log.warning("scraper.extract_failed", url=url, error=str(exc))
        text = None
    try:
        metadata = trafilatura.extract_metadata(html)
    except Exception as exc:
        log.warning("scraper.extract_metadata_failed", url=url, error=str(exc))
        metadata = None

    title: Optional[str] = None
    if metadata is not None and metadata.title:
        title = _strip_site_name(metadata.title.strip(), metadata.sitename) or None
    text = (text or "").strip() or None
    extended = _completed_from_jsonld(html, url, text) if text else None
    if extended is not None:
        return ExtractedArticle(
            text=extended, title=title, body_extension=BODY_EXTENSION_JSONLD_FREE
        )
    return ExtractedArticle(text=text, title=title)


async def _extract_off_loop(html: str, url: str) -> ExtractedArticle:
    """Run extract_article in a thread, refusing a document past the size bound.

    Parsing is synchronous and the page is adversarial, so it runs off the event
    loop, where a slow parse cannot stall every other fetch or defeat the job's
    asyncio timeout. Rendered HTML has no byte bound of its own, so the one the
    httpx path applies is applied here as well.
    """
    if len(html) > _MAX_DOCUMENT_BYTES:
        log.warning(
            "scraper.extract_refused",
            url=url,
            reason="document over size bound",
            size=len(html),
            limit=_MAX_DOCUMENT_BYTES,
        )
        return ExtractedArticle(text=None, title=None)
    return await asyncio.to_thread(extract_article, html, url)


def _result_html(result: Any) -> Optional[str]:
    """Return the raw HTML a Crawl4AI result carried, or None."""
    html = getattr(result, "html", None)
    return html if isinstance(html, str) and html else None


def _pruned_markdown(result: Any) -> Optional[str]:
    """Return Crawl4AI's pruned fit_markdown, or None. Never raw_markdown."""
    fit = getattr(getattr(result, "markdown", None), "fit_markdown", None)
    if isinstance(fit, str) and fit.strip():
        return fit.strip()
    return None


async def _extract_from_browser(
    url: str,
    crawler: Any,
    run_cfg: Any,
    *,
    fallback_event: str,
) -> Optional[FetchedArticle]:
    """Run one browser fetch and extract from it. None means try the httpx path.

    trafilatura reads the rendered HTML first. Pruned markdown is read only when
    that finds no article, and the reason is logged so a page that stopped
    reading as an article is visible rather than silently degraded.
    """
    if run_cfg is not None:
        result = await crawler.arun(url=url, config=run_cfg)
    else:
        result = await crawler.arun(url=url)

    if not getattr(result, "success", False):
        log.info(fallback_event, url=url, reason="browser fetch failed", next="httpx")
        return None

    html = _result_html(result)
    extracted = await _extract_off_loop(html or "", url)
    if extracted.text and len(extracted.text) >= _MIN_ARTICLE_CHARS:
        scraper_extractor_used_total.labels(extractor=Extractor.TRAFILATURA).inc()
        return FetchedArticle(
            text=extracted.text,
            html=html,
            title=extracted.title,
            body_extension=extracted.body_extension,
        )

    reason = "no html in browser result" if html is None else "trafilatura found no article"
    pruned = _pruned_markdown(result)
    if pruned and len(pruned) >= _MIN_ARTICLE_CHARS:
        log.info(fallback_event, url=url, reason=reason, next="pruned_markdown")
        scraper_extractor_used_total.labels(extractor=Extractor.PRUNED_MARKDOWN).inc()
        return FetchedArticle(text=pruned, html=html, title=extracted.title)

    log.info(fallback_event, url=url, reason=f"{reason}, no pruned markdown", next="httpx")
    return None


async def _fetch_pdf_article(
    url: str,
    *,
    proxy: Optional[str],
    guard: Guard,
    timeout: Optional[int] = None,
) -> FetchedArticle:
    """Read a PDF URL as a PDF. The browser renders one as viewer chrome or
    nothing, and trafilatura finds no article in either.

    The proxy and guard are the ones the HTML path of the same caller uses, so
    a deployment routing its fetches through Tor routes its PDFs there too.
    """
    document = await fetch_pdf_document(url, timeout=timeout, guard=guard, proxy=proxy)
    if document is None:
        scraper_extractor_used_total.labels(extractor=Extractor.NONE).inc()
        return FetchedArticle(text=None, html=None)
    scraper_extractor_used_total.labels(extractor=Extractor.PDF).inc()
    return FetchedArticle(
        text=document.text, html=None, title=document.title, body_format=BODY_FORMAT_PDF
    )


async def _clearnet_pdf_article(url: str) -> FetchedArticle:
    """_fetch_pdf_article with the clearnet proxy setting the httpx path uses."""
    return await _fetch_pdf_article(
        url, proxy=settings.tor_proxy_url, guard=guard_for(settings.tor_proxy_url)
    )


async def fetch_article_with_crawler(url: str, crawler: Any, run_cfg: Any = None) -> FetchedArticle:
    """Fetch an article with a crawler the caller opened.

    The crawler's cookies and storage carry over to whatever it fetches next,
    so an article fetch outside a test gets a crawler of its own; see
    create_crawler.

    The address is judged here, before the browser is handed it. The route guard
    judges it too, and that is the point: the route guard is conditional on a
    setting, on this crawl4ai build exposing a hook, and on the route attaching,
    and each of those failing leaves the navigation itself unchecked otherwise.

    Extraction order, all from one crawler.arun(): trafilatura over the rendered
    HTML, then Crawl4AI's pruned markdown, then the guarded httpx path. A PDF
    URL never reaches the crawler, and is read by PyMuPDF instead.
    """
    if await guard_for(settings.tor_proxy_url)(url) is None:
        log.warning("scraper.fetch_refused", url=url, reason="not an external address")
        return FetchedArticle(text=None, html=None)
    if is_pdf_url(url):
        return await _clearnet_pdf_article(url)

    try:
        article = await _extract_from_browser(
            url, crawler, run_cfg, fallback_event="scraper.extractor_fallback"
        )
        if article is not None:
            return article
    except Exception as exc:
        log.warning("scraper.crawl4ai_error", url=url, error=str(exc))
        log.info("scraper.extractor_fallback", url=url, reason="browser raised", next="httpx")

    try:
        return await fetch_article_over_httpx(url)
    except Exception as exc:
        log.warning("scraper.fetch_failed", url=url, error=str(exc))
        scraper_extractor_used_total.labels(extractor=Extractor.NONE).inc()
        return FetchedArticle(text=None, html=None)


# Room in article_fetch_budget_s for what the two bounded parts leave out: the
# address check before the browser, and the browser's own shutdown.
_FETCH_SLACK_S = 5


def article_fetch_budget_s() -> int:
    """Seconds fetch_article may take at most: a browser start, a page, an httpx fetch."""
    return (
        settings.scraper_browser_launch_timeout_s
        + 2 * settings.scraper_request_timeout_s
        + _FETCH_SLACK_S
    )


async def fetch_article(url: str) -> FetchedArticle:
    """Fetch an article standalone, returning its body, title and document.

    Same extraction order as fetch_article_with_crawler, with a browser of its
    own, so no cookie or storage from another page reaches this one.

    The browser part, start included, has scraper_browser_launch_timeout_s
    plus scraper_request_timeout_s. The guarded httpx path then has its own
    scraper_request_timeout_s, so a slow browser never takes the fallback's
    time. The whole fetch fits article_fetch_budget_s.

    A browser that cannot start is logged at error, since every article then
    degrades to httpx. A browser that fails to close after the article was
    read does not throw the article away.

    A PDF URL opens no browser. It is downloaded within
    scraper_request_timeout_s, which the budget already covers, and read by
    PyMuPDF within the PDF page and character bounds.
    """
    if await guard_for(settings.tor_proxy_url)(url) is None:
        log.warning("scraper.fetch_refused", url=url, reason="not an external address")
        return FetchedArticle(text=None, html=None)
    if is_pdf_url(url):
        return await _clearnet_pdf_article(url)

    article: Optional[FetchedArticle] = None
    started = False
    browser_budget = settings.scraper_browser_launch_timeout_s + settings.scraper_request_timeout_s
    try:
        async with asyncio.timeout(browser_budget):
            async with create_crawler() as (crawler, run_cfg):
                started = True
                article = await _extract_from_browser(
                    url, crawler, run_cfg, fallback_event="scraper.extractor_fallback"
                )
    except TimeoutError:
        log.warning("scraper.browser_timeout", url=url, budget_s=browser_budget, next="httpx")
    except Exception as exc:
        if not started:
            log.error("scraper.browser_launch_failed", url=url, error=str(exc)[:500])
        elif article is not None:
            log.warning("scraper.browser_close_failed", url=url, error=str(exc)[:500])
        else:
            log.warning("scraper.crawl4ai_error", url=url, error=str(exc)[:500])
            log.info("scraper.extractor_fallback", url=url, reason="browser raised", next="httpx")
    if article is not None:
        return article

    try:
        async with asyncio.timeout(settings.scraper_request_timeout_s):
            return await fetch_article_over_httpx(url)
    except Exception as exc:
        log.warning("scraper.fetch_failed", url=url, error=str(exc) or type(exc).__name__)
        scraper_extractor_used_total.labels(extractor=Extractor.NONE).inc()
        return FetchedArticle(text=None, html=None)


async def fetch_url(url: str) -> Optional[str]:
    """Fetch an article standalone and return only its body text.

    For callers that judge a page by its text alone, such as the source health
    check. Returns None on complete fetch failure (criteria 1.9).
    """
    return (await fetch_article(url)).text


# ---------------------------------------------------------------------------
# Recursive link extraction (depth-1 only)
# ---------------------------------------------------------------------------

_SKIP_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".svg",
    ".webp",
    ".mp4",
    ".mp3",
    ".avi",
    ".mov",
    ".zip",
    ".tar",
    ".gz",
}
# Note: .pdf is not skipped. fetch_article reads a PDF link with pdf_extract.py.


def extract_article_links(html: str, base_url: str) -> list[str]:
    """Extract article hyperlinks from HTML for depth-1 recursive scraping.

    Filters: same-domain only (if configured), skips media/binary links,
    caps at scraper_max_links_per_page.
    """
    from html.parser import HTMLParser

    base_parsed = urlparse(base_url)
    links: list[str] = []
    seen: set[str] = set()

    class _LinkExtractor(HTMLParser):
        def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
            if tag != "a":
                return
            href = dict(attrs).get("href")
            if not href or href.startswith("#") or href.startswith("javascript:"):
                return
            abs_url = urljoin(base_url, href)
            parsed = urlparse(abs_url)
            if parsed.scheme not in {"http", "https"}:
                return
            # Skip binary/media files
            ext = os.path.splitext(parsed.path)[1].lower()
            if ext in _SKIP_EXTENSIONS:
                return
            # Same-domain filter
            if settings.scraper_follow_same_domain and parsed.netloc != base_parsed.netloc:
                return
            # Skip the base URL itself
            if abs_url.rstrip("/") == base_url.rstrip("/"):
                return
            # Dedup
            canonical = abs_url.rstrip("/")
            if canonical in seen:
                return
            seen.add(canonical)
            links.append(abs_url)

    try:
        _LinkExtractor().feed(html)
    except Exception as exc:
        # The page is adversarial input. Links found before the parser gave up
        # are still returned, and a shortened list says so rather than going
        # quiet. The error is the parser's, not the page's text.
        log.info("scraper.link_extract_failed", url=base_url, error=type(exc).__name__)

    return links[: settings.scraper_max_links_per_page]


async def fetch_html(url: str) -> Optional[str]:
    """Fetch raw HTML from a URL through the guarded path, up to the byte bound.

    Every redirect hop is revalidated and the connection is made to the address
    that was validated, because the page is named by scraped content and a 302
    into the deployment is the shape of the attack.

    The document is bounded and measured after decompression, because the page
    is served by whoever the scraped content pointed us at and its size is
    therefore not ours to choose.
    """
    return await fetch_text(
        url,
        timeout=settings.scraper_request_timeout_s,
        headers={"User-Agent": BROWSER_UA},
        max_redirects=settings.scraper_max_redirects,
        limit=_MAX_DOCUMENT_BYTES,
    )


async def fetch_article_over_httpx(url: str, *, proxy_url: Optional[str] = None) -> FetchedArticle:
    """Download raw HTML through the guarded path, then extract with trafilatura.

    The path for when no browser fetch produced an article. It extracts with the
    same function the browser path does, so a page reads the same either way.

    Args:
        proxy_url: Explicit proxy override. If None, falls back to settings.tor_proxy_url.
    """
    effective_proxy = proxy_url or settings.tor_proxy_url
    if not effective_proxy and (urlparse(url).hostname or "").endswith(".onion"):
        # An empty proxy setting would send a .onion name to the clearnet resolver.
        log.error("scraper.darkweb_fetch_refused", url=url, reason="no tor proxy configured")
        scraper_extractor_used_total.labels(extractor=Extractor.NONE).inc()
        return FetchedArticle(text=None, html=None)
    html = await fetch_text(
        url,
        timeout=settings.scraper_request_timeout_s,
        headers={"User-Agent": BROWSER_UA},
        guard=guard_for(effective_proxy),
        max_redirects=settings.scraper_max_redirects,
        limit=_MAX_DOCUMENT_BYTES,
        proxy=effective_proxy,
    )
    if html is None:
        scraper_extractor_used_total.labels(extractor=Extractor.NONE).inc()
        return FetchedArticle(text=None, html=None)

    extracted = await _extract_off_loop(html, url)
    extractor = Extractor.HTTPX_TRAFILATURA if extracted.text else Extractor.NONE
    scraper_extractor_used_total.labels(extractor=extractor).inc()
    return FetchedArticle(
        text=extracted.text,
        html=html or None,
        title=extracted.title,
        body_extension=extracted.body_extension,
    )


# ---------------------------------------------------------------------------
# Dark web (.onion) — Tor-forced fetching with DNS leak protection
# ---------------------------------------------------------------------------


def validate_onion_url(url: str) -> None:
    """Raise ValueError if URL is not a .onion address.

    DNS leak prevention: ensures .onion traffic is never sent to a clearnet
    DNS resolver. Called before every dark web fetch as defense in depth.
    """
    parsed = urlparse(url)
    if not parsed.netloc.endswith(".onion"):
        raise ValueError(
            f"DNS leak prevention: {url} is not a .onion URL — refusing to fetch via clearnet"
        )
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Dark web URL must use http:// or https:// scheme, got {parsed.scheme}")


@asynccontextmanager
async def create_tor_crawler():
    """Create a Crawl4AI browser instance routed through the Tor SOCKS5 proxy.

    Always uses settings.darkweb_tor_proxy_url — never falls back to direct.
    Timeout is set to darkweb_request_timeout_s (default 90s).
    """
    from crawl4ai import AsyncWebCrawler

    if not os.environ.get("HOME") or os.environ["HOME"] == "/nonexistent":
        # crawl4ai/Playwright needs a writable HOME; container user has none
        os.environ["HOME"] = "/tmp"  # nosec B108

    proxy_kwargs: dict = {"proxy": settings.darkweb_tor_proxy_url}

    try:
        from crawl4ai import BrowserConfig

        try:
            browser_cfg = BrowserConfig(headless=True, enable_stealth=True, **proxy_kwargs)
        except TypeError:
            browser_cfg = BrowserConfig(headless=True, **proxy_kwargs)
        run_cfg = _article_run_config(page_timeout_ms=settings.darkweb_request_timeout_s * 1000)
        async with AsyncWebCrawler(config=browser_cfg) as crawler:
            await install_browser_address_guard(crawler, proxied_guard)
            yield crawler, run_cfg
    except (ImportError, TypeError):
        async with AsyncWebCrawler(**proxy_kwargs) as crawler:
            await install_browser_address_guard(crawler, proxied_guard)
            yield crawler, None


async def fetch_article_via_tor(url: str, crawler: Any, run_cfg: Any = None) -> FetchedArticle:
    """Fetch a .onion URL through Tor. Validates URL before fetching.

    Same extraction order as fetch_article_with_crawler, with three differences:
    - The URL must be .onion (DNS leak prevention), and ValueError says so.
    - The httpx fallback routes through the dark web Tor proxy explicitly.
    - It never falls back to a direct, non-Tor fetch.

    A PDF URL is read by PyMuPDF through the same Tor proxy, never the browser.
    """
    validate_onion_url(url)
    if is_pdf_url(url):
        return await _fetch_pdf_article(
            url,
            proxy=settings.darkweb_tor_proxy_url,
            guard=proxied_guard,
            timeout=settings.darkweb_request_timeout_s,
        )

    try:
        article = await _extract_from_browser(
            url, crawler, run_cfg, fallback_event="scraper.darkweb_extractor_fallback"
        )
        if article is not None:
            return article
    except Exception as exc:
        log.warning("scraper.darkweb_crawl4ai_error", url=url, error=str(exc))
        log.info(
            "scraper.darkweb_extractor_fallback", url=url, reason="browser raised", next="httpx"
        )

    # Fallback: trafilatura via Tor proxy (explicitly passed, not optional)
    try:
        return await fetch_article_over_httpx(url, proxy_url=settings.darkweb_tor_proxy_url)
    except Exception as exc:
        log.warning("scraper.darkweb_fetch_failed", url=url, error=str(exc))
        scraper_extractor_used_total.labels(extractor=Extractor.NONE).inc()
        return FetchedArticle(text=None, html=None)
