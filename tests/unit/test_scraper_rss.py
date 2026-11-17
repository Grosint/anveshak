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
def test_iter_rss_items_yields_nothing_when_the_feed_cannot_be_read():
    """A feed-level failure ends the stream empty rather than raising."""
    from anveshak.scraper import rss as rss_module

    async def _run():
        with patch.object(rss_module, "_fetch_feed_xml", new=AsyncMock(return_value=None)):
            return [item async for item in rss_module.iter_rss_items("https://x.com/f")]

    assert asyncio.run(_run()) == []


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
