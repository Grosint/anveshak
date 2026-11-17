"""A live-blog page is stored one item per post, never as one bundle.

The fixture is a BBC Hindi live page trimmed to its title and its JSON-LD,
fetched 2026-11-17. The format read is schema.org LiveBlogPosting.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from anveshak.scraper.liveblog import parse_live_blog

pytestmark = pytest.mark.unit

_FIXTURE = (
    Path(__file__).resolve().parents[1] / "fixtures" / "article_extraction" / "bbc_hindi_live.html"
)
_PAGE_URL = "https://www.bbc.co.uk/hindi/live/cry869y1j9d9t"


def _page(*nodes: object) -> str:
    scripts = "".join(
        f'<script type="application/ld+json">{json.dumps(node)}</script>' for node in nodes
    )
    return f"<html><head>{scripts}</head><body></body></html>"


def _post(post_id: str, body: str = "A post body.", **extra: object) -> dict:
    return {"@type": "BlogPosting", "@id": post_id, "headline": "H", "articleBody": body, **extra}


class TestParseLiveBlog:
    def test_bbc_live_page_yields_every_post(self):
        live = parse_live_blog(_FIXTURE.read_text(encoding="utf-8"), _PAGE_URL)

        assert live is not None
        assert len(live.posts) == 11
        first = live.posts[0]
        assert first.url == (
            "https://www.bbc.com/hindi/live/cry869y1j9d9t"
            "#post-asset:945237d5-054c-4848-83ef-18dc964ace15"
        )
        assert first.title.startswith("जनता")
        assert len(first.body) > 500
        assert first.published_at == datetime(2026, 11, 17, 6, 52, 10, tzinfo=UTC)
        assert all("#post-asset:" in post.url for post in live.posts)
        assert len({post.url for post in live.posts}) == 11

    def test_article_page_is_not_a_live_blog(self):
        page = _page({"@type": "NewsArticle", "headline": "x", "articleBody": "y"})
        assert parse_live_blog(page) is None

    def test_page_without_jsonld_is_not_a_live_blog(self):
        assert parse_live_blog("<html><body>text</body></html>") is None
        assert parse_live_blog("") is None

    def test_live_blog_inside_graph(self):
        page = _page(
            {
                "@graph": [
                    {"@type": "WebPage"},
                    {
                        "@type": "LiveBlogPosting",
                        "liveBlogUpdate": [_post("https://a.example/l#1")],
                    },
                ]
            }
        )
        live = parse_live_blog(page)
        assert live is not None
        assert [p.url for p in live.posts] == ["https://a.example/l#1"]

    def test_post_without_id_or_body_is_dropped(self):
        page = _page(
            {
                "@type": "LiveBlogPosting",
                "liveBlogUpdate": [
                    _post("https://a.example/l#1"),
                    {"@type": "BlogPosting", "headline": "no id", "articleBody": "x"},
                    _post("https://a.example/l#3", body="   "),
                    _post("javascript:alert(1)"),
                    _post("https://a.example/l#1"),
                ],
            }
        )
        live = parse_live_blog(page)
        assert live is not None
        assert [p.url for p in live.posts] == ["https://a.example/l#1"]

    def test_declared_live_blog_with_no_readable_post_is_empty_not_none(self):
        page = _page({"@type": "LiveBlogPosting", "liveBlogUpdate": [{"@type": "BlogPosting"}]})
        live = parse_live_blog(page)
        assert live is not None
        assert live.posts == ()

    def test_naive_date_is_refused(self):
        page = _page(
            {
                "@type": "LiveBlogPosting",
                "liveBlogUpdate": [
                    _post("https://a.example/l#1", datePublished="2026-11-17T06:52:10")
                ],
            }
        )
        live = parse_live_blog(page)
        assert live is not None
        assert live.posts[0].published_at is None

    def test_unparseable_jsonld_is_ignored(self):
        page = '<html><head><script type="application/ld+json">{not json</script></head></html>'
        assert parse_live_blog(page) is None


# ---------------------------------------------------------------------------
# The RSS path: one feed entry for a live page yields one item per post
# ---------------------------------------------------------------------------


def _resolve(page_html: str | None, text: str | None = None):
    from anveshak.scraper import rss as rss_module
    from anveshak.scraper.fetch import FetchedArticle
    from anveshak.scraper.rss import RssItem

    entry = RssItem(url=_PAGE_URL, title="Live", raw_text="Short summary.")
    page = FetchedArticle(text=text, html=page_html)

    async def _run():
        with patch.object(rss_module, "_fetch_article", new=AsyncMock(return_value=page)):
            return await rss_module._resolve_item(entry, limiter=AsyncMock())

    return asyncio.run(_run())


class TestRssLiveBlog:
    def test_live_page_entry_yields_one_item_per_post(self):
        items = _resolve(_FIXTURE.read_text(encoding="utf-8"), text="the whole bundle " * 200)

        assert len(items) == 11
        assert all("#post-asset:" in item.url for item in items)
        assert all("the whole bundle" not in item.raw_text for item in items)
        assert all(item.published_at is not None for item in items)
        assert {item.published_at_signal for item in items} == {"jsonld_date_published"}
        assert not any(item.body_is_feed_fallback for item in items)

    def test_unparseable_live_page_is_not_stored_as_a_bundle(self):
        page = _page({"@type": "LiveBlogPosting", "liveBlogUpdate": []})
        with patch("anveshak.scraper.rss.log") as log:
            items = _resolve(page, text="the whole bundle " * 200)

        assert items == []
        assert log.warning.call_args.args[0] == "scraper.liveblog_unparsed"

    def test_failed_fetch_marks_the_feed_body_as_fallback(self):
        items = _resolve(None, text=None)

        assert len(items) == 1
        assert items[0].raw_text == "Short summary."
        assert items[0].body_is_feed_fallback is True
