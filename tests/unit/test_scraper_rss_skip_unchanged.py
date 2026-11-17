"""A poll skips the browser for a feed entry already stored and unchanged.

See docs/adr/0013-rss-rereads-an-entry-only-when-its-feed-says-it-changed.md.

Bugs caught:
  1. An entry stored with a full body, whose feed shows no change since, is
     resolved again on every poll and opens a browser for nothing.
  2. An entry the feed says changed after it was stored is skipped, so an edit
     the outlet announced never produces a new item (rule 3).
  3. An entry stored only from its feed summary is skipped, so its full body is
     never fetched.
  5. A feed teaser past the fetched-body bar is taken as the whole article, so
     the skip is never consulted and the page is never fetched.
  4. A failing lookup stops the feed rather than reading every entry as before.

pytest.mark.unit - no DB, no Redis, no network.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest

if TYPE_CHECKING:
    from anveshak.scraper.rss import RssItem, StoredEntry, StoredLookup

pytestmark = pytest.mark.unit

_STORED_AT = datetime(2026, 11, 17, 10, 0, tzinfo=UTC)
_SHORT = "Short summary."
_LONG = "word " * 300  # well past rss_feed_full_text_min_chars
# Past the fetched-body bar and short of the feed bar: the teaser outlets carry.
_TEASER = "word " * 50


def _item(
    *,
    url: str = "https://example.com/story",
    raw_text: str = _SHORT,
    published_at: datetime | None = _STORED_AT - timedelta(hours=2),
    feed_changed_at: datetime | None = _STORED_AT - timedelta(hours=2),
) -> RssItem:
    from anveshak.scraper.rss import RssItem

    return RssItem(
        url=url,
        title="Title",
        raw_text=raw_text,
        published_at=published_at,
        published_at_signal="feed_published" if published_at else None,
        feed_changed_at=feed_changed_at,
    )


def _stored(*, has_full_body: bool = True, last_stored_at: datetime = _STORED_AT) -> StoredEntry:
    from anveshak.scraper.rss import StoredEntry

    return StoredEntry(last_stored_at=last_stored_at, has_full_body=has_full_body)


@pytest.mark.parametrize(
    ("case", "item", "stored", "expected"),
    [
        ("not stored", _item(), None, True),
        ("stored and unchanged", _item(), _stored(), False),
        (
            "feed updated after the stored time",
            _item(feed_changed_at=_STORED_AT + timedelta(minutes=5)),
            _stored(),
            True,
        ),
        (
            "feed updated before the stored time",
            _item(feed_changed_at=_STORED_AT - timedelta(minutes=5)),
            _stored(),
            False,
        ),
        (
            "feed changed exactly at the stored time",
            _item(feed_changed_at=_STORED_AT),
            _stored(),
            False,
        ),
        (
            "no feed date",
            _item(published_at=None, feed_changed_at=None),
            _stored(),
            False,
        ),
        ("stored as summary only", _item(), _stored(has_full_body=False), True),
        ("teaser, page body stored", _item(raw_text=_TEASER), _stored(), False),
        (
            "teaser, only the teaser stored",
            _item(raw_text=_TEASER),
            _stored(has_full_body=False),
            True,
        ),
        (
            "possible live page",
            _item(url="https://example.com/live/india-news-live-updates"),
            _stored(),
            True,
        ),
        (
            "full body and date in the feed",
            _item(raw_text=_LONG),
            _stored(),
            True,
        ),
        (
            "full body in the feed but no date",
            _item(raw_text=_LONG, published_at=None, feed_changed_at=None),
            _stored(),
            False,
        ),
    ],
    ids=lambda v: v if isinstance(v, str) else "",
)
def test_entry_needs_reading(
    case: str, item: RssItem, stored: StoredEntry | None, expected: bool
) -> None:
    from anveshak.scraper.rss import entry_needs_reading

    assert entry_needs_reading(item, stored) is expected, case


# ---------------------------------------------------------------------------
# parse_feed_items: the change stamp is the later of published and updated
# ---------------------------------------------------------------------------

_ATOM = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Test</title>
  <entry>
    <title>Edited after publication</title>
    <link href="https://example.com/edited"/>
    <published>2026-11-17T08:00:00Z</published>
    <updated>2026-11-17T11:30:00Z</updated>
    <summary>Short summary.</summary>
  </entry>
  <entry>
    <title>Updated stamp older than published</title>
    <link href="https://example.com/odd"/>
    <published>2026-11-17T09:00:00Z</published>
    <updated>2026-11-17T07:00:00Z</updated>
    <summary>Short summary.</summary>
  </entry>
  <entry>
    <title>Only updated</title>
    <link href="https://example.com/only-updated"/>
    <updated>2026-11-17T06:15:00Z</updated>
    <summary>Short summary.</summary>
  </entry>
  <entry>
    <title>No date at all</title>
    <link href="https://example.com/undated"/>
    <summary>Short summary.</summary>
  </entry>
</feed>"""


def test_parse_feed_items_sets_the_later_feed_time_as_the_change_stamp() -> None:
    from anveshak.scraper.rss import parse_feed_items

    items = {i.url: i for i in parse_feed_items(_ATOM, "https://example.com/feed")}

    assert items["https://example.com/edited"].feed_changed_at == datetime(
        2026, 11, 17, 11, 30, tzinfo=UTC
    )
    assert items["https://example.com/odd"].feed_changed_at == datetime(
        2026, 11, 17, 9, 0, tzinfo=UTC
    )
    assert items["https://example.com/only-updated"].feed_changed_at == datetime(
        2026, 11, 17, 6, 15, tzinfo=UTC
    )
    assert items["https://example.com/undated"].feed_changed_at is None


def test_parse_feed_items_keeps_published_as_the_publication_time() -> None:
    """The change stamp is separate: published_at still prefers published."""
    from anveshak.scraper.rss import parse_feed_items

    items = {i.url: i for i in parse_feed_items(_ATOM, "https://example.com/feed")}

    assert items["https://example.com/edited"].published_at == datetime(
        2026, 11, 17, 8, 0, tzinfo=UTC
    )


# ---------------------------------------------------------------------------
# iter_rss_items: skipped entries are never resolved
# ---------------------------------------------------------------------------

# Both entries need a fetch (short body), both are dated well before _STORED_AT.
_TWO_SHORT_ENTRIES = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Test Feed</title>
    <item>
      <title>Stored already</title>
      <link>https://example.com/stored</link>
      <description>Short summary.</description>
      <pubDate>Mon, 16 Nov 2026 10:00:00 +0000</pubDate>
    </item>
    <item>
      <title>New story</title>
      <link>https://example.com/new</link>
      <description>Short summary.</description>
      <pubDate>Mon, 16 Nov 2026 12:00:00 +0000</pubDate>
    </item>
  </channel>
</rss>"""


def _recording_resolver(calls: list[str]) -> Callable[..., Awaitable[list[RssItem]]]:
    async def _resolve(item: RssItem, limiter: object) -> list[RssItem]:
        calls.append(item.url)
        return [item]

    return _resolve


async def _read_feed(lookup: StoredLookup | None, calls: list[str]) -> list[str]:
    from anveshak.scraper import rss as rss_module

    with (
        patch.object(rss_module, "_fetch_feed_xml", new=AsyncMock(return_value=_TWO_SHORT_ENTRIES)),
        patch.object(rss_module, "_resolve_item", new=_recording_resolver(calls)),
    ):
        return [
            item.url
            async for item in rss_module.iter_rss_items(
                "https://example.com/feed", stored_lookup=lookup
            )
        ]


def test_iter_rss_items_never_resolves_a_stored_unchanged_entry() -> None:
    lookups: list[list[str]] = []

    async def _lookup(urls: list[str]) -> Mapping[str, StoredEntry]:
        lookups.append(urls)
        return {"https://example.com/stored": _stored()}

    calls: list[str] = []
    from anveshak.scraper import rss as rss_module

    with patch.object(rss_module, "log") as log:
        urls = asyncio.run(_read_feed(_lookup, calls))

    assert urls == ["https://example.com/new"]
    assert calls == ["https://example.com/new"]
    assert lookups == [["https://example.com/stored", "https://example.com/new"]]
    debug_events = [c.args[0] for c in log.debug.call_args_list]
    assert "rss.entry_unchanged_skipped" in debug_events
    summary = [c for c in log.info.call_args_list if c.args[0] == "rss.items_fetched"]
    assert summary and summary[0].kwargs["skipped_unchanged"] == 1


def test_iter_rss_items_reads_everything_when_the_lookup_fails() -> None:
    from anveshak.scraper import rss as rss_module

    async def _lookup(urls: list[str]) -> Mapping[str, StoredEntry]:
        raise RuntimeError("pool closed")

    calls: list[str] = []
    with patch.object(rss_module, "log") as log:
        urls = asyncio.run(_read_feed(_lookup, calls))

    assert urls == ["https://example.com/stored", "https://example.com/new"]
    assert calls == urls
    warnings = [c.args[0] for c in log.warning.call_args_list]
    assert "rss.stored_lookup_failed" in warnings


def test_iter_rss_items_without_a_lookup_reads_everything() -> None:
    calls: list[str] = []
    urls = asyncio.run(_read_feed(None, calls))

    assert calls == urls == ["https://example.com/stored", "https://example.com/new"]
