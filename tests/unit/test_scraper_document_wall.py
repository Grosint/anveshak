"""A page that declares itself walled in its own markup is refused as an article body.

The fixtures are The Hindu articles as the scraper container rendered them on
2026-11-18, with scripts, SVG and unrelated style blocks removed:

- hindu_premium.html: a premium article. The Hindu serves it to everyone as a
  two-paragraph teaser, with class articlepaywall on <body>.
- hindu_metered.html: a free article, fetched third in one browser session.
  The per-session meter had walled it the same way.
- hindu_free.html: a free article fetched first, read whole.

Every one of them carries "'articleType' : 'premium'" in its data layer and a
style sheet naming .articlepaywall, so neither tells a walled page from a free
one. Only the class on <body> does.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from anveshak.scraper.fetch import FetchedArticle, extract_article
from anveshak.scraper.walls import document_wall

pytestmark = pytest.mark.unit

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "article_extraction"
_HINDU = "https://www.thehindu.com/news/national/article71714398.ece"
_FEED_SUMMARY = "The Bhagyalakshmi Temple near Charminar is at the centre of a dispute."


def _fetched(name: str) -> FetchedArticle:
    """The article as the fetch path returns it for the saved render."""
    html = (_FIXTURES / name).read_text(encoding="utf-8")
    extracted = extract_article(html, _HINDU)
    return FetchedArticle(text=extracted.text, html=html, title=extracted.title)


def _resolve(page: FetchedArticle):
    """Resolve one dated RSS entry whose page fetch returns page."""
    from anveshak.scraper import rss as rss_module
    from anveshak.scraper.rss import RssItem

    item = RssItem(
        url=_HINDU,
        title="Charminar temple, explained",
        raw_text=_FEED_SUMMARY,
        published_at=datetime(2026, 11, 18, 9, 0, tzinfo=UTC),
        published_at_signal="feed_published",
    )
    log = MagicMock()

    async def _run():
        with (
            patch.object(rss_module, "_fetch_article", new=AsyncMock(return_value=page)),
            patch.object(rss_module, "log", new=log),
        ):
            return await rss_module._resolve_item(item, limiter=AsyncMock())

    return asyncio.run(_run()), log


class TestDocumentWall:
    @pytest.mark.parametrize("name", ["hindu_premium.html", "hindu_metered.html"])
    def test_a_walled_render_is_recognised(self, name):
        wall = document_wall(_fetched(name).html)

        assert wall is not None
        assert wall.css_class == "articlepaywall"

    def test_a_free_render_is_not_walled(self):
        assert document_wall(_fetched("hindu_free.html").html) is None

    def test_the_class_named_in_a_style_sheet_is_not_a_wall(self):
        html = "<html><head><style>body.articlepaywall .x{}</style></head><body class='art'>"

        assert document_wall(html) is None

    @pytest.mark.parametrize("html", [None, "", "<p>no body tag", "<body class>", "<<>>&#"])
    def test_a_document_without_the_marker_is_not_walled(self, html):
        assert document_wall(html) is None

    def test_the_class_is_matched_as_a_whole_word(self):
        assert document_wall('<body class="art articlepaywall-off">') is None
        assert document_wall('<body class="art ARTICLEPAYWALL">') is not None


class TestRssGate:
    @pytest.mark.parametrize("name", ["hindu_premium.html", "hindu_metered.html"])
    def test_a_walled_page_stores_the_feed_summary_as_a_paywall_fallback(self, name):
        page = _fetched(name)
        # The teaser is longer than the summary, so length alone keeps it.
        assert page.text is not None and len(page.text) > len(_FEED_SUMMARY)

        items, log = _resolve(page)

        assert [i.raw_text for i in items] == [_FEED_SUMMARY]
        assert items[0].body_is_feed_fallback is True
        assert items[0].body_source == "feed"
        fallbacks = [
            c.kwargs for c in log.info.call_args_list if c.args[0] == "rss.body_feed_fallback"
        ]
        assert [f["reason"] for f in fallbacks] == ["paywall"]

    def test_a_free_page_is_stored_whole(self):
        page = _fetched("hindu_free.html")

        items, _ = _resolve(page)

        assert items[0].raw_text == page.text
        assert items[0].body_source == "page"
        assert len(items[0].raw_text) > 3000


class TestScanBound:
    def test_a_body_past_the_scan_bound_is_not_read(self):
        from anveshak.scraper import walls

        head = "<html><head>" + "<meta name='x'>" * (walls._MAX_SCAN_CHARS // 15 + 1)
        html = head + '<body class="art articlepaywall">'
        log = MagicMock()

        with patch.object(walls, "log", new=log):
            assert document_wall(html) is None

        assert [c.args[0] for c in log.info.call_args_list] == ["scraper.document_wall_unreadable"]

    def test_a_body_inside_the_scan_bound_is_read(self):
        from anveshak.scraper import walls

        head = "<html><head>" + "<meta name='x'>" * (walls._MAX_SCAN_CHARS // 30)
        assert document_wall(head + '<body class="articlepaywall">' + "<p>x" * 10**5) is not None
