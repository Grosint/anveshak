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
        stored_hash="old",
        body=BODY,
        declared_title="Kaziranga crash",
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


def _run(feeds=None, *, dry_run: bool = False):
    from unittest.mock import MagicMock

    pool = MagicMock()
    return (
        rx._Run(
            pool=pool,
            redis=AsyncMock(),
            limiter=AsyncMock(),
            feeds=feeds or {},
            dry_run=dry_run,
        ),
        pool,
    )


def _rendered_page(name: str = "hindu_metered.html"):
    """The article as fetch_article returns it for a saved render."""
    from anveshak.scraper.fetch import FetchedArticle, extract_article

    html = (_FIXTURES / name).read_text(encoding="utf-8")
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

    outcome, fetch = _process(_row(platform), run, _rendered_page())

    assert outcome == rx.REFUSED
    fetch.assert_awaited_once_with(_HINDU_URL)
    # Nothing is written, deleted or re-verdicted.
    pool.acquire.assert_not_called()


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
    """The poll once stored the teaser the walled page shows as the article."""
    teaser = _rendered_page("hindu_premium.html")
    assert teaser.text is not None
    row = _row("rss", raw_chars=len(teaser.text))
    run, _ = _run({row["url_or_handle"]: {_HINDU_URL: _feed_item(fallback_reason="paywall")}})
    written = []

    async def _write(pool, item_id, derived, redis, *, labels):
        written.append((derived.raw_text, labels))
        return rx.REPLACED

    with patch.object(rx, "_write_replacement", new=_write):
        outcome, fetch = _process(row, run, teaser)

    fetch.assert_awaited_once_with(_HINDU_URL)

    assert outcome == rx.REPLACED
    assert written == [
        (
            "The Bhagyalakshmi Temple near Charminar is at the centre of a dispute.",
            {"body_source": "feed"},
        )
    ]


def test_a_whole_body_stored_while_the_article_was_free_is_kept() -> None:
    """The Hindu put an article stored whole, 3982 characters, behind its wall later.

    The feed summary the poll now falls back to is 77 characters. Only a
    stored body no longer than the page's own teaser is replaced by it.
    """
    row = _row("rss", raw_chars=3982)
    run, pool = _run({row["url_or_handle"]: {_HINDU_URL: _feed_item(fallback_reason="paywall")}})

    outcome, _ = _process(row, run, _rendered_page("hindu_premium.html"))

    assert outcome == rx.REFUSED
    pool.acquire.assert_not_called()


def test_a_paywall_summary_is_refused_when_the_teaser_cannot_be_read() -> None:
    from anveshak.scraper.fetch import FetchedArticle

    row = _row("rss", raw_chars=711)
    run, pool = _run({row["url_or_handle"]: {_HINDU_URL: _feed_item(fallback_reason="paywall")}})

    outcome, _ = _process(row, run, FetchedArticle(text=None, html=None))

    assert outcome == rx.REFUSED
    pool.acquire.assert_not_called()


def test_a_web_page_under_the_web_bar_leaves_the_stored_row_unchanged() -> None:
    """The web rows are judged by the same gate the crawl applies before storing."""
    from anveshak.scraper.fetch import FetchedArticle

    run, pool = _run()

    outcome, _ = _process(_row("web"), run, FetchedArticle(text="Home Menu Login", html=None))

    assert outcome == rx.REFUSED
    pool.acquire.assert_not_called()


def test_a_paywall_summary_is_refused_when_the_page_is_free_today() -> None:
    """The wall the poll met may have been a meter; the stored body may be whole."""
    row = _row("rss", raw_chars=3901)
    run, pool = _run({row["url_or_handle"]: {_HINDU_URL: _feed_item(fallback_reason="paywall")}})

    outcome, _ = _process(row, run, _rendered_page("hindu_free.html"))

    assert outcome == rx.REFUSED
    pool.acquire.assert_not_called()


@pytest.mark.parametrize("platform", ["web", "rss"])
def test_a_fetch_that_failed_leaves_the_stored_row_unchanged(platform) -> None:
    """A page that did not load today says nothing about the body stored before."""
    from anveshak.scraper.fetch import FetchedArticle

    run, pool = _run()

    outcome, _ = _process(_row(platform), run, FetchedArticle(text=None, html=None))

    assert outcome == rx.REFUSED
    pool.acquire.assert_not_called()


def test_a_url_robots_txt_now_disallows_leaves_the_stored_row_unchanged() -> None:
    import asyncio

    from anveshak.scraper import fetch as fetch_module

    run, pool = _run()
    with (
        patch.object(fetch_module, "check_robots_allowed", new=AsyncMock(return_value=False)),
        patch.object(fetch_module, "fetch_article", new=AsyncMock()) as fetch,
    ):
        outcome = asyncio.run(rx._process_row(_row("web"), run))

    assert outcome == rx.REFUSED
    fetch.assert_not_awaited()
    pool.acquire.assert_not_called()


def _verdicts():
    recorded = []

    async def apply_verdict(conn, item_id, verdict, *, arq_pool):
        recorded.append((item_id, verdict))

    return recorded, apply_verdict


@pytest.mark.parametrize("platform", ["web", "rss"])
def test_a_stored_teaser_of_a_walled_page_is_marked_low_quality(platform) -> None:
    """The poll stored the teaser as the article, and the feed no longer has its summary."""
    from anveshak.quality import override_verdict

    teaser = _rendered_page("hindu_premium.html")
    assert teaser.text is not None
    run, _ = _run()
    recorded, apply_verdict = _verdicts()

    with patch.object(rx, "apply_verdict", new=apply_verdict):
        outcome, _ = _process(_row(platform, raw_chars=len(teaser.text)), run, teaser)

    assert outcome == rx.WALLED
    assert recorded == [("item-1", override_verdict("paywall"))]


def test_a_dry_run_marks_nothing() -> None:
    teaser = _rendered_page("hindu_premium.html")
    assert teaser.text is not None
    run, pool = _run(dry_run=True)
    recorded, apply_verdict = _verdicts()

    with patch.object(rx, "apply_verdict", new=apply_verdict):
        outcome, _ = _process(_row("rss", raw_chars=len(teaser.text)), run, teaser)

    assert outcome == rx.WALLED
    assert recorded == []
    pool.acquire.assert_not_called()


_LIVE_PAGE = "https://www.bbc.com/hindi/live/cry869y1j9d9t"
_LIVE_POST = f"{_LIVE_PAGE}#post-asset:945237d5-054c-4848-83ef-18dc964ace15"


def _live_page():
    from anveshak.scraper.fetch import FetchedArticle

    html = (_FIXTURES / "bbc_hindi_live.html").read_text(encoding="utf-8")
    return FetchedArticle(text="The whole live page, every post run together. " * 200, html=html)


def test_a_live_blog_post_out_of_its_feed_is_read_as_that_post_alone() -> None:
    """The live page holds every post; a post's row takes its own post, never the page."""
    row = _row("rss", url=_LIVE_POST, raw_chars=300)
    run, _ = _run()
    written = []

    async def _write(pool, item_id, derived, redis, *, labels):
        written.append(derived.raw_text)
        return rx.REPLACED

    with patch.object(rx, "_write_replacement", new=_write):
        outcome, fetch = _process(row, run, _live_page())

    fetch.assert_awaited_once_with(_LIVE_PAGE)
    assert outcome == rx.REPLACED
    assert len(written) == 1
    assert written[0].startswith("दिल्ली के मंत्री प्रवेश वर्मा")
    assert "every post run together" not in written[0]


def test_a_live_blog_post_the_page_no_longer_holds_leaves_the_row_unchanged() -> None:
    row = _row("rss", url=f"{_LIVE_PAGE}#post-asset:gone", raw_chars=300)
    run, pool = _run()

    outcome, _ = _process(row, run, _live_page())

    assert outcome == rx.REFUSED
    pool.acquire.assert_not_called()
