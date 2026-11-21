"""Unit tests for RSS feed fetcher (services/scraper/anveshak/scraper/rss.py).

All tests run on CPU with no external dependencies (network mocked via httpx.MockTransport).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_MINIMAL_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Test Feed</title>
    <item>
      <title>J-20 spotted near Hotan airbase</title>
      <link>https://example.com/j20-hotan</link>
      <description>Short summary.</description>
      <pubDate>Thu, 01 Jan 2026 10:00:00 +0000</pubDate>
    </item>
    <item>
      <title>PAF JF-17 Block III deliveries</title>
      <link>https://example.com/jf17-block3</link>
      <description>Pakistan Air Force received three additional JF-17 Block III fighters today, bringing the total delivered under the latest batch to twelve aircraft. The upgraded variant features an AESA radar and extended-range PL-15 missiles.</description>
      <pubDate>Thu, 01 Jan 2026 12:00:00 +0000</pubDate>
    </item>
  </channel>
</rss>"""

_EMPTY_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Empty</title></channel></rss>"""


_REAL_ASYNC_CLIENT = httpx.AsyncClient


def _public_dns():
    """Patch resolution so the guarded fetch path judges the host as external.

    The fetch goes through anveshak.net.safe_fetch now, which resolves the name
    and connects to the address it approved. Tests must not depend on a
    resolver, so the answer is fixed here.
    """
    return patch(
        "anveshak.net.url_safety._resolve_host",
        new=AsyncMock(return_value=["93.184.216.34"]),
    )


def _feed_client(content: bytes, status: int = 200):
    """Build a client factory serving content over httpx.MockTransport.

    A real client rather than a stand-in, so the streamed, size-bounded read the
    fetcher performs is exercised instead of mocked past. The real class is
    captured at import, before the patch that puts this factory in its place.
    """

    def _factory(*args, **kwargs):
        def _handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status_code=status, content=content)

        return _REAL_ASYNC_CLIENT(transport=httpx.MockTransport(_handler))

    return _factory


def _failing_client(exc: Exception):
    """Build a client factory whose every request raises exc."""

    def _factory(*args, **kwargs):
        def _handler(request: httpx.Request) -> httpx.Response:
            raise exc

        return _REAL_ASYNC_CLIENT(transport=httpx.MockTransport(_handler))

    return _factory


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_rss_content_hash_deterministic():
    """Same article text always produces the same SHA-256 content_hash."""
    from anveshak.scraper.normalise import compute_content_hash

    text = "Pakistan Air Force received three additional JF-17 Block III fighters."
    assert compute_content_hash(text) == compute_content_hash(text)
    assert len(compute_content_hash(text)) == 64  # SHA-256 hex


@pytest.mark.unit
def test_rss_item_url_non_empty():
    """Every RssItem returned by parse_feed_items has a non-empty url."""
    from anveshak.scraper.rss import parse_feed_items

    items = parse_feed_items(_MINIMAL_RSS, "https://example.com/feed")
    assert all(item.url for item in items), "All RssItems must have a non-empty url"


@pytest.mark.unit
def test_rss_published_at_timezone_aware():
    """Every RssItem.published_at must be timezone-aware (never naive)."""
    from anveshak.scraper.rss import parse_feed_items

    items = parse_feed_items(_MINIMAL_RSS, "https://example.com/feed")
    assert items, "Expected at least one item"
    for item in items:
        assert item.published_at is not None, f"published_at missing for {item.url}"
        assert item.published_at.tzinfo is not None, (
            f"published_at for {item.url} is naive — must be timezone-aware"
        )


@pytest.mark.unit
def test_rss_short_summary_triggers_full_fetch():
    """Entry with summary < rss_full_text_min_chars triggers fetch_article() for full text."""
    from anveshak.scraper import rss as rss_module

    full_text = (
        "Full article: J-20 stealth fighters have been observed at Hotan airbase "
        "in satellite imagery from multiple commercial providers, confirming a "
        "significant forward deployment along the Line of Actual Control."
    )

    async def _run():
        from anveshak.scraper.fetch import FetchedArticle

        fetched = AsyncMock(return_value=FetchedArticle(text=full_text, html=None))
        with (
            patch("anveshak.scraper.rss.fetch_article", new=fetched),
            patch(
                "anveshak.scraper.rss.validate_external_url_resolved",
                new=AsyncMock(return_value=True),
            ),
            patch("anveshak.scraper.rss.check_robots_allowed", new=AsyncMock(return_value=True)),
            patch("anveshak.net.safe_fetch.httpx.AsyncClient", new=_feed_client(_MINIMAL_RSS)),
            _public_dns(),
        ):
            items = await rss_module.fetch_rss_items("https://example.com/feed")

        # First item has short summary ("Short summary.") → full_text should be used
        matches = [i for i in items if "j20-hotan" in i.url]
        assert matches, "Expected item with url containing 'j20-hotan'"
        assert matches[0].raw_text == full_text

    asyncio.run(_run())


@pytest.mark.unit
def test_rss_empty_feed_returns_empty_list():
    """An RSS feed with no entries returns [] without raising."""
    from anveshak.scraper import rss as rss_module

    async def _run():
        with (
            patch("anveshak.net.safe_fetch.httpx.AsyncClient", new=_feed_client(_EMPTY_RSS)),
            _public_dns(),
        ):
            items = await rss_module.fetch_rss_items("https://example.com/feed")

        assert items == []

    asyncio.run(_run())


@pytest.mark.unit
def test_rss_feed_fetch_failure_returns_empty_list():
    """Network failure fetching the feed returns [] — never raises."""
    from anveshak.scraper import rss as rss_module

    async def _run():
        with (
            patch(
                "anveshak.net.safe_fetch.httpx.AsyncClient",
                new=_failing_client(httpx.ConnectError("Connection refused")),
            ),
            _public_dns(),
        ):
            items = await rss_module.fetch_rss_items("https://dead-feed.example.com/feed")

        assert items == []

    asyncio.run(_run())


@pytest.mark.unit
def test_fetch_py_user_agent_not_bot_declared():
    """fetch.py User-Agent must not contain 'Anveshak/1.0' — that string is a bot declaration."""
    import inspect

    import anveshak.scraper.fetch as fetch_module

    source = inspect.getsource(fetch_module)
    assert "Anveshak/1.0" not in source, (
        "User-Agent 'Anveshak/1.0' detected in fetch.py — this identifies us as a bot. "
        "Use a real browser UA string."
    )


# ---------------------------------------------------------------------------
# Title: the feed's first, the page's headline when the feed gave none
# ---------------------------------------------------------------------------

_LONG_BODY = (
    "The police arrested the owner of the minibus involved in the fatal accident "
    "near Kaziranga National Park from central Assam's Nagaon district on Sunday. "
) * 4


def _resolve_with_page(feed_title: str, page_title):
    from anveshak.scraper import rss as rss_module
    from anveshak.scraper.fetch import FetchedArticle
    from anveshak.scraper.rss import RssItem

    item = RssItem(url="https://example.com/a", title=feed_title, raw_text="Short summary.")
    page = FetchedArticle(text=_LONG_BODY, html=None, title=page_title)

    async def _run():
        with patch.object(rss_module, "_fetch_article", new=AsyncMock(return_value=page)):
            return await rss_module._resolve_item(item, limiter=AsyncMock())

    resolved = asyncio.run(_run())
    assert len(resolved) == 1
    return resolved[0]


@pytest.mark.unit
def test_rss_feed_title_wins_over_page_title():
    resolved = _resolve_with_page("Owner of minibus arrested", "Some page headline")
    assert resolved is not None
    assert resolved.title == "Owner of minibus arrested"


@pytest.mark.unit
@pytest.mark.parametrize("feed_title", ["", "_Sections_"])
def test_rss_page_title_stands_in_for_an_unusable_feed_title(feed_title):
    resolved = _resolve_with_page(feed_title, "Owner of minibus in Assam accident arrested")
    assert resolved is not None
    assert resolved.title == "Owner of minibus in Assam accident arrested"
    assert resolved.raw_text == _LONG_BODY.strip()


# ---------------------------------------------------------------------------
# iter_rss_items: each entry is handed over as soon as it is resolved
# ---------------------------------------------------------------------------


def _resolver_recording(
    calls: list[str], posts_per_url: dict[str, int]
) -> Callable[..., Awaitable[list]]:
    """Build a _resolve_item stand-in that records each entry it is asked for.

    An entry listed in posts_per_url resolves to that many items, as a live blog
    resolves to one item per post. Any other entry resolves to itself.
    """
    from dataclasses import replace

    async def _resolve(item: Any, limiter: object) -> list:
        calls.append(item.url)
        count = posts_per_url.get(item.url, 1)
        if count == 1:
            return [item]
        return [replace(item, url=f"{item.url}#post-{n}") for n in range(count)]

    return _resolve


@pytest.mark.unit
def test_iter_rss_items_yields_an_entry_before_resolving_the_next():
    """The first entry reaches the caller before the second is resolved.

    This is the property the job relies on to store an entry before the next
    one opens a browser, so a timeout loses only the entry in flight.
    """
    from anveshak.scraper import rss as rss_module

    async def _run():
        calls: list[str] = []
        with (
            patch.object(rss_module, "_fetch_feed_xml", new=AsyncMock(return_value=_MINIMAL_RSS)),
            patch.object(rss_module, "_resolve_item", new=_resolver_recording(calls, {})),
        ):
            stream = rss_module.iter_rss_items("https://example.com/feed")
            first = await anext(stream)
            assert first.url == "https://example.com/j20-hotan"
            assert calls == ["https://example.com/j20-hotan"]

            rest = [item async for item in stream]

        assert [item.url for item in rest] == ["https://example.com/jf17-block3"]
        assert calls == ["https://example.com/j20-hotan", "https://example.com/jf17-block3"]

    asyncio.run(_run())


@pytest.mark.unit
def test_iter_rss_items_yields_each_live_blog_post_as_its_own_item():
    """A live page resolving to several posts yields them one by one, in feed order."""
    from anveshak.scraper import rss as rss_module

    async def _run():
        calls: list[str] = []
        resolver = _resolver_recording(calls, {"https://example.com/j20-hotan": 3})
        with (
            patch.object(rss_module, "_fetch_feed_xml", new=AsyncMock(return_value=_MINIMAL_RSS)),
            patch.object(rss_module, "_resolve_item", new=resolver),
        ):
            urls = [item.url async for item in rss_module.iter_rss_items("https://x.com/f")]

        assert urls == [
            "https://example.com/j20-hotan#post-0",
            "https://example.com/j20-hotan#post-1",
            "https://example.com/j20-hotan#post-2",
            "https://example.com/jf17-block3",
        ]

    asyncio.run(_run())


@pytest.mark.unit
def test_iter_rss_items_raises_when_the_feed_cannot_be_read(serve_error):
    """A feed-level failure raises with the fetch's reason, so the poll can
    record the source's health; it is not an empty feed."""
    from anveshak.scraper import rss as rss_module

    async def _run():
        with serve_error(httpx.ConnectError("connection refused")):
            return [item async for item in rss_module.iter_rss_items("https://x.com/f")]

    with pytest.raises(rss_module.FeedUnreadableError, match="connection refused"):
        asyncio.run(_run())


@pytest.mark.unit
def test_iter_rss_items_raises_on_a_feed_with_no_entries(serve_bytes):
    """The rule the health probe applies to a feed: no entries is a failure."""
    from anveshak.scraper import rss as rss_module

    async def _run():
        with serve_bytes(b'<?xml version="1.0"?><rss version="2.0"><channel/></rss>'):
            return [item async for item in rss_module.iter_rss_items("https://x.com/f")]

    with pytest.raises(rss_module.FeedUnreadableError, match="no entries"):
        asyncio.run(_run())


@pytest.mark.unit
def test_fetch_rss_items_returns_every_resolved_item_in_order():
    """fetch_rss_items keeps returning the whole feed as one list."""
    from anveshak.scraper import rss as rss_module

    async def _run():
        calls: list[str] = []
        resolver = _resolver_recording(calls, {"https://example.com/jf17-block3": 2})
        with (
            patch.object(rss_module, "_fetch_feed_xml", new=AsyncMock(return_value=_MINIMAL_RSS)),
            patch.object(rss_module, "_resolve_item", new=resolver),
        ):
            return await rss_module.fetch_rss_items("https://x.com/f")

    assert [item.url for item in asyncio.run(_run())] == [
        "https://example.com/j20-hotan",
        "https://example.com/jf17-block3#post-0",
        "https://example.com/jf17-block3#post-1",
    ]


# ---------------------------------------------------------------------------
# Feed teaser or whole article: a feed body is the article only when it is long
# ---------------------------------------------------------------------------

# Two teasers of the length the live feeds carried, 200 to 258 characters, and
# a body of the length a feed carrying the whole article gives.
_TEASER = (
    "Security forces intercepted a convoy near the border on Tuesday, officials "
    "said, as tensions rose after a week of clashes. Three people were detained "
    "and a quantity of arms was recovered, according to a statement from police."
)
_PAGE_BODY = _TEASER + " " + ("The full report continues with detail from the scene. " * 20)
_FEED_ARTICLE = "The outlet carries the whole article in its feed. " * 25


def _resolve_entry(raw_text: str, page, *, url: str = "https://example.com/story"):
    """Resolve one dated, non-live entry with the page fetch replaced.

    Returns the resolved items, the fetch mock and the module log mock.
    """
    from datetime import UTC, datetime
    from unittest.mock import MagicMock

    from anveshak.scraper import rss as rss_module
    from anveshak.scraper.rss import RssItem

    item = RssItem(
        url=url,
        title="Convoy intercepted",
        raw_text=raw_text,
        published_at=datetime(2026, 11, 17, 9, 0, tzinfo=UTC),
        published_at_signal="feed_published",
    )
    fetch = AsyncMock(return_value=page)
    log = MagicMock()

    async def _run():
        with (
            patch.object(rss_module, "_fetch_article", new=fetch),
            patch.object(rss_module, "log", new=log),
        ):
            return await rss_module._resolve_item(item, limiter=AsyncMock())

    return asyncio.run(_run()), fetch, log


@pytest.mark.unit
def test_a_teaser_past_the_fetched_body_minimum_still_fetches_the_page():
    """The live bug: a 250-character summary was stored as the whole article."""
    from anveshak.scraper.fetch import FetchedArticle
    from anveshak.scraper.settings import settings

    assert settings.rss_full_text_min_chars <= len(_TEASER) < 260

    items, fetch, _ = _resolve_entry(_TEASER, FetchedArticle(text=_PAGE_BODY, html=None))

    fetch.assert_awaited_once()
    assert fetch.await_args is not None
    assert fetch.await_args.kwargs["document_only"] is False
    assert [i.raw_text for i in items] == [_PAGE_BODY.strip()]
    assert items[0].body_source == "page"
    assert items[0].body_is_feed_fallback is False


@pytest.mark.unit
def test_a_page_body_completed_from_jsonld_says_so():
    """An analyst must be able to tell which items were completed from JSON-LD."""
    from anveshak.scraper.fetch import FetchedArticle

    page = FetchedArticle(text=_PAGE_BODY, html=None, body_extension="jsonld_free")
    items, _, _ = _resolve_entry(_TEASER, page)

    assert items[0].body_source == "page"
    assert items[0].body_extension == "jsonld_free"


@pytest.mark.unit
def test_a_page_body_as_rendered_has_no_extension():
    from anveshak.scraper.fetch import FetchedArticle

    items, _, _ = _resolve_entry(_TEASER, FetchedArticle(text=_PAGE_BODY, html=None))

    assert items[0].body_extension is None


@pytest.mark.unit
def test_a_feed_fallback_never_claims_an_extension():
    """The extended page body was refused, so the stored feed body was not extended."""
    from anveshak.scraper.fetch import FetchedArticle

    page = FetchedArticle(text="Too short.", html=None, body_extension="jsonld_free")
    items, _, _ = _resolve_entry(_TEASER, page)

    assert items[0].body_source == "feed"
    assert items[0].body_extension is None


@pytest.mark.unit
def test_an_entry_linking_a_pdf_records_that_its_body_is_a_pdf():
    """An analyst must be able to tell an item read out of a PDF apart."""
    from anveshak.scraper.fetch import FetchedArticle

    page = FetchedArticle(text=_PAGE_BODY, html=None, body_format="pdf")
    items, _, _ = _resolve_entry(_TEASER, page)

    assert items[0].body_source == "page"
    assert items[0].body_format == "pdf"


@pytest.mark.unit
def test_a_feed_fallback_never_claims_the_pdf_format():
    from anveshak.scraper.fetch import FetchedArticle

    page = FetchedArticle(text="Too short.", html=None, body_format="pdf")
    items, _, _ = _resolve_entry(_TEASER, page)

    assert items[0].body_source == "feed"
    assert items[0].body_format is None


@pytest.mark.unit
def test_a_pdf_entry_needing_only_a_date_fetches_nothing():
    """A PDF has no markup to read a date from, so its bytes are not fetched as a page."""
    from anveshak.scraper import rss as rss_module

    fetch_html = AsyncMock()

    async def _run():
        with (
            patch.object(
                rss_module, "validate_external_url_resolved", AsyncMock(return_value=True)
            ),
            patch.object(rss_module, "check_robots_allowed", AsyncMock(return_value=True)),
            patch.object(rss_module, "fetch_html", new=fetch_html),
        ):
            return await rss_module._fetch_article(
                "https://example.com/circular.pdf", AsyncMock(), document_only=True
            )

    article = asyncio.run(_run())

    fetch_html.assert_not_called()
    assert article.html is None and article.text is None


@pytest.mark.unit
def test_a_feed_carrying_the_whole_article_is_not_fetched():
    """A 1200-character content:encoded body is the article; no browser opens."""
    _feed_with_body = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">
  <channel>
    <title>Test Feed</title>
    <item>
      <title>Whole article in the feed</title>
      <link>https://example.com/whole</link>
      <description>Short summary.</description>
      <content:encoded><![CDATA[<p>{_FEED_ARTICLE}</p>]]></content:encoded>
      <pubDate>Thu, 01 Jan 2026 10:00:00 +0000</pubDate>
    </item>
  </channel>
</rss>""".encode()
    from anveshak.scraper import rss as rss_module

    assert len(_FEED_ARTICLE.strip()) >= 1200

    async def _run():
        fetch = AsyncMock()
        with (
            patch.object(
                rss_module, "_fetch_feed_xml", new=AsyncMock(return_value=_feed_with_body)
            ),
            patch.object(rss_module, "_fetch_article", new=fetch),
        ):
            items = await rss_module.fetch_rss_items("https://example.com/feed")
        return items, fetch

    items, fetch = asyncio.run(_run())

    fetch.assert_not_awaited()
    assert len(items) == 1
    assert items[0].raw_text == _FEED_ARTICLE.strip()
    assert items[0].body_source == "feed"
    assert items[0].body_is_feed_fallback is False


@pytest.mark.unit
def test_the_feed_article_bar_sits_above_the_fetched_body_bar():
    """Threshold invariant: one setting, one purpose.

    A feed body is taken as the article only past a bar higher than the one a
    fetched page has to clear, so a teaser that would pass as a page body is
    still fetched.
    """
    from anveshak.scraper.settings import settings

    assert settings.rss_feed_full_text_min_chars > settings.rss_full_text_min_chars


def _fallback_lines(log) -> list[dict]:
    return [c.kwargs for c in log.info.call_args_list if c.args[0] == "rss.body_feed_fallback"]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("case", "page_text", "reason"),
    [
        ("fetch returned nothing", None, "fetch_failed"),
        ("page body under the fetched-body bar", "Too short.", "too_short"),
        (
            "paywall interstitial",
            "Subscribe to continue reading. This article is for subscribers only. "
            "Already a subscriber? Sign in to read the full story. " * 4,
            "paywall",
        ),
        # A page whose extraction kept only the standfirst is not an upgrade on
        # the feed's own teaser.
        ("page shorter than the feed body", _TEASER[:-20], "not_longer_than_feed"),
    ],
    ids=["fetch_failed", "too_short", "paywall", "not_longer_than_feed"],
)
def test_a_fetched_body_that_does_not_beat_the_feed_falls_back_and_says_why(
    case, page_text, reason
):
    from anveshak.scraper.fetch import FetchedArticle
    from anveshak.scraper.settings import settings

    if reason == "not_longer_than_feed":
        assert len(page_text) >= settings.rss_full_text_min_chars

    items, _, log = _resolve_entry(_TEASER, FetchedArticle(text=page_text, html=None))

    assert [i.raw_text for i in items] == [_TEASER], case
    assert items[0].body_is_feed_fallback is True
    assert items[0].body_source == "feed"
    assert _fallback_lines(log) == [
        {"url": "https://example.com/story", "feed_chars": len(_TEASER), "reason": reason}
    ]


@pytest.mark.unit
def test_a_fetched_body_used_logs_no_fallback():
    from anveshak.scraper.fetch import FetchedArticle

    _, _, log = _resolve_entry(_TEASER, FetchedArticle(text=_PAGE_BODY, html=None))

    assert _fallback_lines(log) == []


@pytest.mark.unit
def test_an_article_fetch_that_raises_logs_a_warning_with_the_error():
    """It was a debug line, so a fetcher failing on every entry was invisible."""
    from unittest.mock import MagicMock

    from anveshak.scraper import rss as rss_module

    log = MagicMock()

    async def _run():
        with (
            patch.object(
                rss_module,
                "validate_external_url_resolved",
                new=AsyncMock(side_effect=RuntimeError("browser crashed")),
            ),
            patch.object(rss_module, "log", new=log),
        ):
            return await rss_module._fetch_article("https://example.com/a", AsyncMock())

    article = asyncio.run(_run())

    assert article.text is None
    warnings = [c for c in log.warning.call_args_list if c.args[0] == "rss.article_fetch_failed"]
    assert len(warnings) == 1
    assert warnings[0].kwargs["error"] == "browser crashed"
    assert warnings[0].kwargs["error_type"] == "RuntimeError"
    assert warnings[0].kwargs["url"] == "https://example.com/a"


@pytest.mark.unit
def test_the_feed_summary_counts_the_entries_that_fell_back():
    """rss.items_fetched says how many items hold only the feed body."""
    from dataclasses import replace
    from unittest.mock import MagicMock

    from anveshak.scraper import rss as rss_module

    async def _resolve(item, limiter):
        if "j20" in item.url:
            return [replace(item, body_is_feed_fallback=True)]
        return [item]

    log = MagicMock()

    async def _run():
        with (
            patch.object(rss_module, "_fetch_feed_xml", new=AsyncMock(return_value=_MINIMAL_RSS)),
            patch.object(rss_module, "_resolve_item", new=_resolve),
            patch.object(rss_module, "log", new=log),
        ):
            return await rss_module.fetch_rss_items("https://example.com/feed")

    asyncio.run(_run())

    summary = [c for c in log.info.call_args_list if c.args[0] == "rss.items_fetched"]
    assert len(summary) == 1
    assert summary[0].kwargs["count"] == 2
    assert summary[0].kwargs["feed_fallback"] == 1
