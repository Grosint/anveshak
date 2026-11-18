"""scripts/reextract_content.py: what one stored item becomes."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from anveshak.scraper.derive import derive_content

pytestmark = pytest.mark.unit


def _load():
    path = Path(__file__).resolve()
    while not (path / "uv.lock").is_file():
        path = path.parent
    spec = importlib.util.spec_from_file_location(
        "reextract_content", path / "scripts" / "reextract_content.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolve their module through sys.modules.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


rx = _load()

BODY = "Police probe into the Kaziranga collision found the speed limiter had been removed. " * 3


def _plan(**overrides):
    args = dict(
        platform="web",
        stored_hash="old",
        stored_raw_chars=9000,
        body=BODY,
        declared_title="Kaziranga crash",
        rss_min_chars=200,
    )
    args.update(overrides)
    return rx.plan_item(**args)


def test_new_text_is_replaced_with_derived_fields() -> None:
    outcome, derived = _plan()
    assert outcome == rx.REPLACED
    assert derived == derive_content(BODY, "Kaziranga crash")


def test_same_hash_is_unchanged() -> None:
    outcome, derived = _plan(stored_hash=derive_content(BODY).content_hash)
    assert (outcome, derived) == (rx.UNCHANGED, None)


def test_web_item_without_a_body_is_unfetchable() -> None:
    assert _plan(body=None) == (rx.UNFETCHABLE, None)


def test_rss_item_holding_its_feed_summary_is_kept() -> None:
    # The poll keeps a feed summary when the page fetch fails or is a paywall.
    assert _plan(platform="rss", body=None, stored_raw_chars=173) == (rx.KEPT_SUMMARY, None)


def test_rss_item_holding_page_clutter_is_unfetchable() -> None:
    assert _plan(platform="rss", body=None, stored_raw_chars=9000) == (rx.UNFETCHABLE, None)


@pytest.mark.parametrize(
    ("typed", "escaped"),
    [("Hindu", "Hindu"), ("100%", "100\\%"), ("a_b", "a\\_b"), ("x\\y", "x\\\\y")],
)
def test_source_filter_escapes_like_wildcards(typed: str, escaped: str) -> None:
    assert rx.escape_like(typed) == escaped


# ---------------------------------------------------------------------------
# _process_row: a refused fetch leaves the stored row as it is
# ---------------------------------------------------------------------------

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "article_extraction"
_HINDU_URL = "https://www.thehindu.com/news/national/article71714398.ece"


def _row(platform: str, **overrides):
    row = {
        "id": "item-1",
        "topic_id": "topic-1",
        "source_id": "src-1",
        "url": _HINDU_URL,
        "content_hash": "stored-hash",
        "title": "Charminar temple, explained",
        "raw_chars": 3900,
        "platform": platform,
        "source_name": "The Hindu",
        "url_or_handle": "https://www.thehindu.com/feeder/default.rss",
    }
    row.update(overrides)
    return row


def _run(feeds=None):
    from unittest.mock import MagicMock

    pool = MagicMock()
    return (
        rx._Run(
            pool=pool,
            redis=AsyncMock(),
            limiter=AsyncMock(),
            feeds=feeds or {},
            rss_min_chars=200,
            dry_run=False,
        ),
        pool,
    )


def _walled_page():
    from anveshak.scraper.fetch import FetchedArticle, extract_article

    html = (_FIXTURES / "hindu_metered.html").read_text(encoding="utf-8")
    extracted = extract_article(html, _HINDU_URL)
    return FetchedArticle(text=extracted.text, html=html, title=extracted.title)


def _process(row, run, page):
    import asyncio

    from anveshak.scraper import fetch as fetch_module

    with (
        patch.object(fetch_module, "check_robots_allowed", new=AsyncMock(return_value=True)),
        patch.object(fetch_module, "fetch_article", new=AsyncMock(return_value=page)) as fetch,
    ):
        outcome = asyncio.run(rx._process_row(row, run))
    return outcome, fetch


@pytest.mark.parametrize("platform", ["web", "rss"])
def test_a_walled_page_leaves_the_stored_row_unchanged(platform) -> None:
    run, pool = _run()

    outcome, fetch = _process(_row(platform), run, _walled_page())

    assert outcome == rx.REFUSED
    fetch.assert_awaited_once_with(_HINDU_URL)
    # Nothing is written, deleted or re-verdicted.
    pool.acquire.assert_not_called()


def test_each_fetched_row_gets_a_browser_of_its_own() -> None:
    """The script once shared one browser, and The Hindu's meter walled row three on."""
    import dataclasses

    assert "crawler" not in {f.name for f in dataclasses.fields(rx._Run)}
    assert rx.__file__ is not None
    assert "fetch_article_with_crawler" not in Path(rx.__file__).read_text(encoding="utf-8")


def _feed_item(*, fallback_reason):
    from anveshak.scraper.rss import RssItem

    return RssItem(
        url=_HINDU_URL,
        title="Charminar temple, explained",
        raw_text="The Bhagyalakshmi Temple near Charminar is at the centre of a dispute.",
        body_is_feed_fallback=True,
        body_source="feed",
        fallback_reason=fallback_reason,
    )


def test_a_feed_summary_kept_for_a_failed_fetch_never_replaces_the_stored_body() -> None:
    """A fetch that failed today says nothing about the body stored on an earlier day."""
    row = _row("rss")
    run, pool = _run(
        {row["url_or_handle"]: {_HINDU_URL: _feed_item(fallback_reason="fetch_failed")}}
    )

    outcome, fetch = _process(row, run, None)

    assert outcome == rx.REFUSED
    fetch.assert_not_awaited()
    pool.acquire.assert_not_called()


def test_a_feed_summary_kept_for_a_paywall_replaces_a_stored_teaser() -> None:
    row = _row("rss", raw_chars=711)
    run, _ = _run({row["url_or_handle"]: {_HINDU_URL: _feed_item(fallback_reason="paywall")}})
    written = []

    async def _write(pool, item_id, derived, redis, *, labels):
        written.append((derived.raw_text, labels))
        return rx.REPLACED

    with patch.object(rx, "_write_replacement", new=_write):
        outcome, _ = _process(row, run, None)

    assert outcome == rx.REPLACED
    assert written == [
        (
            "The Bhagyalakshmi Temple near Charminar is at the centre of a dispute.",
            {"body_source": "feed"},
        )
    ]
