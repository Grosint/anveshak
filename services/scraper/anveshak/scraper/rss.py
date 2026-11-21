"""News source adapter for RSS and Atom collection - issues #43, #42.

An outlet is configuration: a feed URL on a Source row. Feed autodiscovery is
deliberately absent, because several surveyed outlets publish feeds that no
document links to.

Body per entry:
  1. Parse the feed via feedparser (sync, run in executor).
  2. Read every body the entry offers - each content element and the summary -
     as text, and keep the longest. An element's presence is never taken as the
     presence of text: one surveyed outlet emits a content element on every item
     and never fills it, and its empty wrapper is longer in markup than the
     threshold it has to clear in words.
  3. Below rss_feed_full_text_min_chars of text, fetch the article from the
     publisher, subject to robots.txt and the per-domain gap a crawl would give.
     The bar is well above a teaser's length: outlets put 200 to 260 characters
     of summary in a feed, and taking that as the article stored teasers.
  4. The fetched body is used only when it clears rss_full_text_min_chars, is
     not a paywall, and is longer than the feed body. Otherwise the item falls
     back to the feed body, logged as rss.body_feed_fallback with the reason.
     An entry is never discarded while it still has text, and never stored
     while it has none. The fallback is marked, so the writer can skip it when
     the full article is already stored for the same URL, and every item
     records in body_source whether its body is the page or the feed.
  5. A fetched page that declares a schema.org LiveBlogPosting yields one item
     per post rather than one item bundling every post. See liveblog.py.

Publication Time per entry:
  1. The date the feed states, ``published`` first and ``updated`` second.
     An Atom outlet that emits only ``updated`` is not an undated outlet.
  2. Otherwise the extraction library reads the article document.
  3. Otherwise None. Unknown stays unknown - writing the collection time here is
     what made Capture Time unusable as a timeline in the first place.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Final, Literal, Optional, Protocol

import structlog
from anveshak.net.safe_fetch import FetchResult, fetch
from anveshak.net.url_safety import validate_external_url_resolved
from bs4 import BeautifulSoup

from .body_gate import (
    REFUSED_FETCH_FAILED,
    REFUSED_PAYWALL,
    REFUSED_TOO_SHORT,
    RefusalReason,
    judge_page_body,
)
from .clean import usable_title
from .fetch import (
    BROWSER_UA,
    BodyExtension,
    BodyFormat,
    FetchedArticle,
    check_robots_allowed,
    fetch_article,
    fetch_html,
    is_pdf_url,
)
from .liveblog import looks_like_live_page, parse_live_blog
from .publication_time import (
    SIGNAL_FEED_PUBLISHED,
    SIGNAL_FEED_UPDATED,
    SIGNAL_JSONLD_DATE_PUBLISHED,
    extract_publication_time,
    source_config_for,
)
from .rate_limiter import DomainRateLimiter
from .settings import settings

log = structlog.get_logger(__name__)


# Every reader here is bounded, because a feed is adversarial input and its
# publisher chooses the size of everything in it. Each bound reports itself, so
# a truncated read does not read downstream as an outlet that publishes little.

# One wrapper element is enough to make a parse arbitrarily expensive.
_MAX_BODY_FRAGMENT_CHARS = 512 * 1024
# Per entry, because the fragment bound alone still lets one entry carry a
# thousand fragments.
_MAX_BODY_BLOCKS = 8
# Read after decompression, so a small compressed response that expands without
# limit is refused rather than buffered. A feed far past this is not a feed.
_MAX_FEED_BYTES = 16 * 1024 * 1024
# The article document the date is read from. extract_publication_time asks its
# caller for this, because the fetcher is what knows how much it fetched.
_MAX_ARTICLE_DOCUMENT_CHARS = 4 * 1024 * 1024


# Where an item's body came from, recorded in its labels under this key.
# SQL_STORED_RSS_ENTRIES in jobs.py reads the key and the page value as
# literals; a test there pins them to these constants.
BodySource = Literal["page", "feed"]
BODY_SOURCE_LABEL: Final = "body_source"
BODY_SOURCE_PAGE: Final[BodySource] = "page"
BODY_SOURCE_FEED: Final[BodySource] = "feed"
# An exception's text is logged up to this length. A browser error embeds
# its whole call log, which buries every other line of the job's log.
_MAX_LOGGED_ERROR_CHARS = 500


class FeedUnreadableError(Exception):
    """The feed itself could not be read, as opposed to one of its entries.

    Raised by iter_rss_items so the poll can record the source's health. The
    message is the reason an analyst reads in sources.health_error.
    """


class _RateLimiter(Protocol):
    """The per-domain gap enforcer. DomainRateLimiter satisfies this."""

    async def wait(self, url: str) -> None: ...


@dataclass(frozen=True)
class RssItem:
    url: str
    title: str
    raw_text: str  # feed body or fetched article, always text and never markup
    # Publication time in UTC, or None when neither the feed nor the article
    # document asserted one.
    published_at: Optional[datetime] = None
    # Which evidence produced published_at, so an analyst can weigh it. None
    # exactly when published_at is None.
    published_at_signal: Optional[str] = None
    # True when the article fetch was needed and gave no usable body, so
    # raw_text is the short feed body. The writer skips such an item when the full article
    # is already stored for the same URL, rather than storing a second, shorter
    # copy of the same story.
    body_is_feed_fallback: bool = False
    # Why the fetched page was refused when body_is_feed_fallback is set: one
    # of the FALLBACK_* reasons. None for every other item. Not stored; a
    # caller rewriting a stored row reads it to tell a page that is walled from
    # a fetch that failed this time.
    fallback_reason: Optional[FallbackReason] = None
    # Where raw_text came from: BODY_SOURCE_PAGE when it is the fetched page,
    # BODY_SOURCE_FEED when it is what the feed carried, whether the feed body
    # was long enough or the fetch fell back to it. Stored in the labels, so the
    # skip in ADR 0013 can tell a stored teaser from a short real article.
    body_source: BodySource = BODY_SOURCE_FEED
    # Set when part of a page body came from somewhere other than the rendered
    # page: BODY_EXTENSION_JSONLD_FREE when its end is the page's free JSON-LD
    # articleBody. Stored in the labels beside body_source; None for a body
    # that is what the page showed, and for every feed body.
    body_extension: Optional[BodyExtension] = None
    # BODY_FORMAT_PDF when raw_text was read out of a PDF the entry linked.
    # Stored in the labels beside body_source; None for a web page body and for
    # every feed body.
    body_format: Optional[BodyFormat] = None
    # The latest time the feed gives for the entry, the later of published and
    # updated. Only the change stamp a poll compares with what it stored, never
    # the Publication Time. None when the feed gives no date.
    feed_changed_at: Optional[datetime] = None


@dataclass(frozen=True)
class StoredEntry:
    """What the topic already holds for one feed entry's URL."""

    # The newest created_at among the rows stored under the URL.
    last_stored_at: datetime
    # True when one of those rows holds a full body: one fetched from the page,
    # or one as long as a feed carrying the whole article gives. Decided in
    # SQL_STORED_RSS_ENTRIES, so a stored teaser is read again.
    has_full_body: bool


# Looks up what a topic already holds for a feed's entry URLs, in one call per
# feed. URLs with nothing stored are absent from the mapping.
StoredLookup = Callable[[list[str]], Awaitable[Mapping[str, StoredEntry]]]


# ---------------------------------------------------------------------------
# Feed parsing
# ---------------------------------------------------------------------------


def _fragment_text(fragment: str, url: str) -> str:
    """Return the readable text of an HTML feed fragment.

    Feeds carry bodies as escaped HTML. Its tags are not content, and counting
    them as length is what lets an empty wrapper pass for an article.
    """
    if not fragment:
        return ""
    if len(fragment) > _MAX_BODY_FRAGMENT_CHARS:
        log.warning(
            "rss.body_fragment_too_large",
            url=url,
            size=len(fragment),
            limit=_MAX_BODY_FRAGMENT_CHARS,
        )
        fragment = fragment[:_MAX_BODY_FRAGMENT_CHARS]
    text = BeautifulSoup(fragment, "lxml").get_text(separator=" ")
    # A non-breaking space is markup padding, not a word.
    return " ".join(text.replace("\xa0", " ").split())


def _entry_body(entry: Mapping[str, Any], url: str) -> str:
    """Return the richest body the entry offers, as text.

    Every candidate is measured after the markup comes off, and the longest
    wins. Preferring content over summary by position instead would hand the
    corpus an empty string from the one outlet that always emits an empty
    content element.
    """
    candidates: list[str] = []

    for block in (entry.get("content") or ())[:_MAX_BODY_BLOCKS]:
        value = block.get("value") if isinstance(block, Mapping) else None
        if value:
            candidates.append(_fragment_text(value, url))

    summary = entry.get("summary")
    if summary:
        candidates.append(_fragment_text(summary, url))

    if not candidates:
        return ""
    return max(candidates, key=len)


def _entry_published_at(
    entry: Mapping[str, Any],
) -> tuple[Optional[datetime], Optional[str]]:
    """Return the date the feed stated and the signal that produced it.

    feedparser exposes a parsed struct only when the entry carried a parseable
    date, and normalises it to UTC. ``updated`` is read after ``published``
    because an Atom outlet that emits only ``updated`` would otherwise read as
    an outlet that publishes no dates at all.
    """
    for key, signal in (
        ("published_parsed", SIGNAL_FEED_PUBLISHED),
        ("updated_parsed", SIGNAL_FEED_UPDATED),
    ):
        stated = _entry_time(entry, key)
        if stated is not None:
            return stated, signal
    return None, None


def _entry_changed_at(entry: Mapping[str, Any]) -> Optional[datetime]:
    """Return the latest time the feed gives for the entry, or None.

    The later of ``published`` and ``updated``, since an outlet that bumps
    either on an edit is saying the entry changed. A poll compares it with the
    time it stored the entry; it is never the Publication Time.
    """
    stated = [
        t
        for t in (_entry_time(entry, "published_parsed"), _entry_time(entry, "updated_parsed"))
        if t is not None
    ]
    return max(stated, default=None)


def _entry_time(entry: Mapping[str, Any], key: str) -> Optional[datetime]:
    """Return the feedparser struct under key as a UTC datetime, or None.

    Membership first: feedparser answers a get of an absent ``updated_parsed``
    with ``published_parsed`` and a DeprecationWarning. That fallback is not
    a time the feed stated for the key, and would be read twice.
    """
    if key not in entry:
        return None
    parsed = entry[key]
    if not parsed:
        return None
    try:
        return datetime(*parsed[:6], tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def parse_feed_items(
    xml_bytes: bytes,
    feed_url: str,
    *,
    limit: Optional[int] = None,
) -> list[RssItem]:
    """Parse RSS/Atom XML bytes with feedparser (blocking - call via executor).

    limit caps the entries read. It defaults to the poll cycle's cap, and the
    Backfill passes its own: a historic walk reads a page of archive at a time
    and has no reason to be bounded by what one live poll should collect.
    """
    import feedparser  # lazy import — only used here

    feed = feedparser.parse(xml_bytes)
    items: list[RssItem] = []
    effective_limit = settings.rss_max_items_per_fetch if limit is None else limit

    for entry in feed.entries[:effective_limit]:
        url: str = entry.get("link", "").strip()
        if not url:
            continue

        published_at, signal = _entry_published_at(entry)
        items.append(
            RssItem(
                url=url,
                title=entry.get("title", "").strip(),
                raw_text=_entry_body(entry, url),
                published_at=published_at,
                published_at_signal=signal,
                feed_changed_at=_entry_changed_at(entry),
            )
        )

    return items


# ---------------------------------------------------------------------------
# Article fetch
# ---------------------------------------------------------------------------


async def _fetch_feed_xml(feed_url: str) -> bytes:
    """Fetch the feed document through the guarded path, up to the byte bound.

    Raises FeedUnreadableError, carrying the fetch's own reason, when no body came.

    Streamed rather than buffered whole, and measured after decompression. A
    ten megabyte gzip response expanding to gigabytes is one request, and
    ``resp.content`` would have it resident before anything could object.

    The feed URL is a source the operator configured, but a feed that redirects
    chooses the final host itself, so every hop is validated rather than the
    first.
    """
    result = await fetch(
        feed_url,
        timeout=settings.scraper_request_timeout_s,
        headers={"User-Agent": BROWSER_UA},
        max_redirects=settings.scraper_max_redirects,
        limit=_MAX_FEED_BYTES,
    )
    if not isinstance(result, FetchResult):
        raise FeedUnreadableError(result.reason)
    return result.body


async def _fetch_article(
    url: str,
    limiter: _RateLimiter,
    *,
    document_only: bool = False,
) -> FetchedArticle:
    """Fetch one article link, under SSRF validation, robots.txt and the gap.

    The link is chosen by the feed, not by the operator, so it is validated
    before any request leaves - including the robots.txt request, which is made
    to a host the feed named and would otherwise be the unguarded one.

    The per-domain gap is taken before robots.txt for the same reason: an entry
    list naming a hundred hosts would otherwise issue a hundred unthrottled
    requests and only then start being polite.

    document_only fetches the markup without a browser. It is the path for an
    entry whose body is fine and whose date is not, where rendering buys
    nothing and a browser per entry is what an undated feed would cost.

    Returns an empty FetchedArticle rather than raising, because a body we
    could not fetch is a degraded entry and not a failed feed.
    """
    try:
        if not await validate_external_url_resolved(url):
            log.warning("rss.article_fetch_refused", url=url, reason="not an external address")
            return FetchedArticle(text=None, html=None)
        await limiter.wait(url)
        if not await check_robots_allowed(url):
            log.info("rss.article_fetch_disallowed", url=url, reason="robots.txt")
            return FetchedArticle(text=None, html=None)
        if document_only:
            if is_pdf_url(url):
                # A PDF has no markup to read a date from, and fetching it as a
                # page would download the whole document for nothing. The
                # date reader logs the unknown date.
                return FetchedArticle(text=None, html=None)
            return FetchedArticle(text=None, html=await fetch_html(url))
        return await fetch_article(url)
    except Exception as exc:
        log.warning(
            "rss.article_fetch_failed",
            url=url,
            error_type=type(exc).__name__,
            error=str(exc)[:_MAX_LOGGED_ERROR_CHARS],
        )
        return FetchedArticle(text=None, html=None)


# Why a fetched page body was refused and the feed body kept, as logged: the
# shared gate's reasons (body_gate), and one of the feed's own.
FallbackReason = Literal[RefusalReason, "not_longer_than_feed"]
FALLBACK_FETCH_FAILED: Final[FallbackReason] = REFUSED_FETCH_FAILED
FALLBACK_TOO_SHORT: Final[FallbackReason] = REFUSED_TOO_SHORT
FALLBACK_PAYWALL: Final[FallbackReason] = REFUSED_PAYWALL
FALLBACK_NOT_LONGER_THAN_FEED: Final[FallbackReason] = "not_longer_than_feed"


def judge_fetched_body(
    article: FetchedArticle, url: str, feed_chars: int
) -> tuple[Optional[str], Optional[FallbackReason]]:
    """Return (body, None) when the fetched body is usable, else (None, reason).

    Usable means it passes the gate every writer applies (judge_page_body)
    with rss_full_text_min_chars as the bar, and is longer than the feed_chars
    of body the feed already gave. A page whose extraction kept only its
    standfirst is no better than the feed's teaser.
    """
    text, reason = judge_page_body(article, url, min_chars=settings.rss_full_text_min_chars)
    if text is None:
        return None, reason
    if len(text) <= feed_chars:
        return None, FALLBACK_NOT_LONGER_THAN_FEED
    return text, None


def body_from_article(article: FetchedArticle, url: str, *, feed_chars: int = 0) -> Optional[str]:
    """Return the fetched body if it is usable, else None.

    feed_chars is the length of the body the feed gave for the same entry, which
    the fetched body has to beat. 0 for a caller with no feed body to compare.
    """
    return judge_fetched_body(article, url, feed_chars)[0]


def _date_from_article(
    article: FetchedArticle, url: str
) -> tuple[Optional[datetime], Optional[str]]:
    """Read the Publication Time the article document asserts, if any."""
    if not article.html:
        log.info("rss.publication_time_unknown", url=url, reason="no document fetched")
        return None, None

    extracted = extract_publication_time(
        article.html,
        source_config_for(url),
        max_document_chars=_MAX_ARTICLE_DOCUMENT_CHARS,
    )
    if extracted is None:
        log.info("rss.publication_time_unknown", url=url, reason="no signal in document")
        return None, None
    return extracted.instant, extracted.signal


async def live_blog_items(article: FetchedArticle, url: str) -> Optional[list[RssItem]]:
    """One item per post when the page is a live blog, else None.

    A page that declares a live blog and yields no post is not stored at all,
    so the result is an empty list rather than None: storing it as one item
    is the bundle this exists to prevent.
    """
    if not article.html:
        return None
    # Off the event loop: the page is up to the fetch bound of adversarial
    # markup and JSON, and parsing it inline would stall every other job.
    live_blog = await asyncio.to_thread(parse_live_blog, article.html, url)
    if live_blog is None:
        return None
    if not live_blog.posts:
        log.warning(
            "scraper.liveblog_unparsed",
            url=url,
            reason="page declares LiveBlogPosting and no post could be read",
        )
        return []
    log.info("scraper.liveblog_split", url=url, posts=len(live_blog.posts))
    return [
        RssItem(
            url=post.url,
            title=post.title,
            raw_text=post.body,
            published_at=post.published_at,
            published_at_signal=(
                SIGNAL_JSONLD_DATE_PUBLISHED if post.published_at is not None else None
            ),
            body_source=BODY_SOURCE_PAGE,
        )
        for post in live_blog.posts
    ]


def _entry_needs_fetch(item: RssItem) -> tuple[bool, bool]:
    """Return whether the entry needs its body, and its date, from the page.

    The one place this is decided, so _resolve_item and entry_needs_reading
    cannot disagree about which entries cost a fetch.
    """
    # Against the feed bar, not the fetched-body bar: a teaser clears the second
    # and is still not the article.
    needs_body = len(item.raw_text) < settings.rss_feed_full_text_min_chars
    needs_date = item.published_at is None
    return needs_body, needs_date


def entry_needs_reading(item: RssItem, stored: Optional[StoredEntry]) -> bool:
    """Return False only for an entry a poll can skip without losing anything.

    Skipped means not resolved and not yielded, so no browser is opened for it.
    That holds only when every one of these is true:

    1. Resolving it would fetch the page. An entry the feed carries in full
       costs nothing, and an edit to its feed body changes its content_hash.
    2. It is not a possible live page, whose posts only the page lists.
    3. The topic holds a row for its URL with a full body. A row stored from
       the feed summary alone is read again for the full body.
    4. The feed gives no time after that row was stored. An outlet that bumps
       the entry's date on an edit gets it read again, and a changed text is
       stored as a new item (rule 3).

    An outlet that edits an article without touching the feed's date is not
    read again. See ADR 0013.
    """
    if stored is None:
        return True
    if not any(_entry_needs_fetch(item)):
        return True
    if looks_like_live_page(item.url):
        return True
    if not stored.has_full_body:
        return True
    return item.feed_changed_at is not None and item.feed_changed_at > stored.last_stored_at


async def _resolve_item(item: RssItem, limiter: _RateLimiter) -> list[RssItem]:
    """Complete one entry: fetch its body and its date only where needed.

    Returns the items the entry stands for: one, or one per post when the
    fetched page is a live blog. Returns [] when the entry has no text at all,
    or is a live blog with no readable post. Everything else degrades to what
    the feed gave.
    """
    body = item.raw_text
    title = item.title
    published_at, signal = item.published_at, item.published_at_signal
    fallback = False
    fallback_reason: Optional[FallbackReason] = None
    source = BODY_SOURCE_FEED
    extension: Optional[BodyExtension] = None
    body_format: Optional[BodyFormat] = None

    needs_body, needs_date = _entry_needs_fetch(item)
    # A live page is fetched even when the feed gave a body and a date, since
    # only the page says which posts it holds. Stored from the feed alone it
    # would be one item under the page URL, the bundle the split prevents.
    maybe_live = looks_like_live_page(item.url)

    if needs_body or needs_date or maybe_live:
        article = await _fetch_article(item.url, limiter, document_only=not needs_body)
        posts = await live_blog_items(article, item.url)
        if posts is not None:
            return posts
        if maybe_live and not article.html:
            # Not stored under the page URL: the next poll fetches it again.
            log.warning(
                "scraper.liveblog_fetch_failed",
                url=item.url,
                reason="live page could not be fetched, so its posts are unknown",
            )
            return []
        if needs_body:
            # Off the event loop: the gate parses the page's adversarial markup.
            fetched, reason = await asyncio.to_thread(
                judge_fetched_body, article, item.url, len(item.raw_text)
            )
            if fetched is not None:
                body = fetched
                source = BODY_SOURCE_PAGE
                extension = article.body_extension
                body_format = article.body_format
            else:
                fallback = True
                fallback_reason = reason
                log.info(
                    "rss.body_feed_fallback",
                    url=item.url,
                    feed_chars=len(item.raw_text),
                    reason=reason,
                )
        # The feed's title wins. The page's own headline stands in only when the
        # feed gave none worth keeping.
        if not usable_title(title) and article.title:
            title = article.title
        if needs_date:
            published_at, signal = _date_from_article(article, item.url)

    body = body or title
    if not body.strip():
        log.info("rss.item_empty", url=item.url, reason="no body in feed or article")
        return []

    return [
        RssItem(
            url=item.url,
            title=title,
            raw_text=body,
            published_at=published_at,
            published_at_signal=signal,
            body_is_feed_fallback=fallback,
            fallback_reason=fallback_reason,
            body_source=source,
            body_extension=extension,
            body_format=body_format,
        )
    ]


async def iter_rss_items(
    feed_url: str,
    *,
    limiter: Optional[_RateLimiter] = None,
    stored_lookup: Optional[StoredLookup] = None,
) -> AsyncGenerator[RssItem, None]:
    """Fetch and parse an RSS or Atom feed, yielding each item once resolved.

    Yields up to rss_max_items_per_fetch entries' worth of items, each carrying
    text rather than markup and a Publication Time wherever one is recoverable.
    A live blog yields one item per post.

    An item is handed over before the next entry is resolved, so a caller that
    stores each one as it arrives keeps everything read before it is cancelled.
    Resolving an entry can open a browser, which is what makes a whole feed slow.

    limiter is the per-domain gap shared across the feeds of one poll cycle. A
    caller polling several feeds passes one, so two feeds from the same
    publisher do not each get their own allowance.

    stored_lookup says what the caller already holds for the feed's entry URLs.
    It is called once per feed, and an entry entry_needs_reading rejects is
    skipped before any fetch. Without one, every entry is resolved. A lookup
    that fails is logged and every entry is resolved, as without one.

    Raises FeedUnreadableError, before yielding anything, when the feed cannot be
    fetched, does not parse, or holds no entries: the rules the health probe
    applies to a feed. A failure reading one entry never raises; that entry
    degrades to what the feed gave.
    """
    xml_bytes = await _fetch_feed_xml(feed_url)

    try:
        loop = asyncio.get_running_loop()
        items = await loop.run_in_executor(None, parse_feed_items, xml_bytes, feed_url)
    except Exception as exc:
        log.warning("rss.feed_parse_failed", url=feed_url, error=str(exc))
        # The parser's message can quote the feed, which its author chose.
        raise FeedUnreadableError(f"Feed does not parse ({type(exc).__name__})") from exc

    if not items:
        log.info("rss.feed_empty", url=feed_url)
        raise FeedUnreadableError("Feed reachable but contains no entries")

    effective_limiter = limiter if limiter is not None else DomainRateLimiter()
    stored = await _stored_entries(stored_lookup, items, feed_url)

    # Counted as they are yielded. A stream cancelled part way logs neither
    # summary, since the job's own timeout is what reports that.
    total = 0
    undated = 0
    skipped = 0
    feed_fallback = 0
    for item in items:
        if not entry_needs_reading(item, stored.get(item.url)):
            skipped += 1
            log.debug("rss.entry_unchanged_skipped", feed_url=feed_url, url=item.url)
            continue
        for resolved in await _resolve_item(item, effective_limiter):
            total += 1
            if resolved.published_at is None:
                undated += 1
            if resolved.body_is_feed_fallback:
                feed_fallback += 1
            yield resolved

    if undated:
        log.info("rss.items_undated", feed_url=feed_url, count=undated, total=total)

    # Info when entries were skipped, so a feed that yields little is seen to
    # have been read rather than to have stalled, and when items hold only the
    # feed body, so a feed whose pages never fetch is seen at all.
    summary = log.info if skipped or feed_fallback else log.debug
    summary(
        "rss.items_fetched",
        feed_url=feed_url,
        count=total,
        skipped_unchanged=skipped,
        feed_fallback=feed_fallback,
    )


async def _stored_entries(
    stored_lookup: Optional[StoredLookup], items: list[RssItem], feed_url: str
) -> Mapping[str, StoredEntry]:
    """Return what the caller holds for the feed's entries, or nothing.

    Fail-open: the skip only saves time, so a failed lookup costs the time and
    never the entries.
    """
    if stored_lookup is None:
        return {}
    try:
        return await stored_lookup([item.url for item in items])
    except Exception as exc:
        log.warning(
            "rss.stored_lookup_failed",
            feed_url=feed_url,
            error=str(exc),
            reason="every entry is read, as if nothing were stored",
        )
        return {}


async def fetch_rss_items(
    feed_url: str,
    *,
    limiter: Optional[_RateLimiter] = None,
) -> list[RssItem]:
    """Fetch and parse an RSS or Atom feed, returning every item at once.

    For callers that want the whole feed as a list. A caller that stores items
    should use iter_rss_items instead, so it keeps what it read if cut short.

    Never raises: returns [] on any feed-level failure.
    """
    try:
        return [item async for item in iter_rss_items(feed_url, limiter=limiter)]
    except FeedUnreadableError as exc:
        log.warning("rss.feed_unreadable", url=feed_url, reason=str(exc))
        return []
