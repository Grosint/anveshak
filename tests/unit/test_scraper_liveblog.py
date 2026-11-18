"""A live-blog page is stored one item per post, never as one bundle.

The fixture is a BBC Hindi live page trimmed to its title and its JSON-LD,
fetched 2026-11-17. The format read is schema.org LiveBlogPosting.
"""

from __future__ import annotations

import asyncio
import json
import time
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
_EXAMPLE_PAGE = "https://a.example/l"


def _page(*nodes: object) -> str:
    scripts = "".join(
        f'<script type="application/ld+json">{json.dumps(node)}</script>' for node in nodes
    )
    return f"<html><head>{scripts}</head><body></body></html>"


def _post(post_id: str, body: str = "A post body.", **extra: object) -> dict:
    return {"@type": "BlogPosting", "@id": post_id, "headline": "H", "articleBody": body, **extra}


class TestParseLiveBlog:
    @pytest.mark.parametrize(
        ("post_id", "stored"),
        [
            ("https://a.example/l#7", "https://a.example/l#7"),
            ("https://a.example/l/post/7", "https://a.example/l/post/7"),
            ("https://mirror.example/l#7", "https://a.example/l#7"),
            ("https://gov.example/press/release-7", None),
            ("https://mirror.example/other#7", None),
            ("https://a.example/" + "x" * 3000, None),
        ],
    )
    def test_post_url_is_anchored_to_the_page_host(self, post_id, stored):
        page = _page({"@type": "LiveBlogPosting", "liveBlogUpdate": [_post(post_id)]})
        live = parse_live_blog(page, _EXAMPLE_PAGE)
        assert live is not None
        assert [p.url for p in live.posts] == ([stored] if stored else [])

    def test_deeply_nested_jsonld_is_skipped_not_raised(self):
        nested = "[" * 200_000 + "]" * 200_000
        page = (
            f'<html><head><script type="application/ld+json">{nested}</script>'
            f'<script type="application/ld+json">'
            f"{json.dumps({'@type': 'LiveBlogPosting', 'liveBlogUpdate': [_post('https://a.example/l#1')]})}"
            "</script></head></html>"
        )
        live = parse_live_blog(page, _EXAMPLE_PAGE)
        assert live is not None and len(live.posts) == 1

    def test_bbc_live_page_yields_every_post(self):
        live = parse_live_blog(_FIXTURE.read_text(encoding="utf-8"), _PAGE_URL)

        assert live is not None
        assert len(live.posts) == 11
        first = live.posts[0]
        # The ids name bbc.com; the page was fetched from bbc.co.uk, and the
        # post is stored on the page's own host.
        assert first.url == (
            "https://www.bbc.co.uk/hindi/live/cry869y1j9d9t"
            "#post-asset:945237d5-054c-4848-83ef-18dc964ace15"
        )
        assert first.title.startswith("जनता")
        assert len(first.body) > 500
        assert first.published_at == datetime(2026, 11, 17, 6, 52, 10, tzinfo=UTC)
        assert all("#post-asset:" in post.url for post in live.posts)
        assert len({post.url for post in live.posts}) == 11

    def test_article_page_is_not_a_live_blog(self):
        page = _page({"@type": "NewsArticle", "headline": "x", "articleBody": "y"})
        assert parse_live_blog(page, _EXAMPLE_PAGE) is None

    def test_page_without_jsonld_is_not_a_live_blog(self):
        assert parse_live_blog("<html><body>text</body></html>", _EXAMPLE_PAGE) is None
        assert parse_live_blog("", _EXAMPLE_PAGE) is None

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
        live = parse_live_blog(page, _EXAMPLE_PAGE)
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
        live = parse_live_blog(page, _EXAMPLE_PAGE)
        assert live is not None
        assert [p.url for p in live.posts] == ["https://a.example/l#1"]

    def test_declared_live_blog_with_no_readable_post_is_empty_not_none(self):
        page = _page({"@type": "LiveBlogPosting", "liveBlogUpdate": [{"@type": "BlogPosting"}]})
        live = parse_live_blog(page, _EXAMPLE_PAGE)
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
        live = parse_live_blog(page, _EXAMPLE_PAGE)
        assert live is not None
        assert live.posts[0].published_at is None

    # The Hindu builds articleBody from the post element's textContent, so a
    # <style> or <script> inside the post lands in it. Post 463265 of the
    # cyclone Akvan live page, read 2026-11-18, was an image alt text and an
    # iframe-resize script and nothing else.
    _HINDU_EMBED = (
        "iframe.oembed{width:100%;border:none}function whenAvailable(e,i){var n=500;"
        "window.setTimeout(function(){window[e]?i(window[e]):window.setTimeout("
        "arguments.callee,n)},n)}whenAvailable(`iFrameResize`,function(){iFrameResize("
        "{log:false,checkOrigin:false})});"
    )

    def test_post_that_is_only_embed_code_is_dropped(self):
        page = _page(
            {
                "@type": "LiveBlogPosting",
                "liveBlogUpdate": [
                    _post("https://a.example/l#1", body="Akvan.jpg" + self._HINDU_EMBED),
                    _post("https://a.example/l#2"),
                ],
            }
        )
        live = parse_live_blog(page, _EXAMPLE_PAGE)
        assert live is not None
        assert [p.url for p in live.posts] == ["https://a.example/l#2"]

    @pytest.mark.parametrize(
        "code",
        [
            _HINDU_EMBED,
            " div.card{color:red}",
            " function track(){return 1}",
            " window.dataLayer=window.dataLayer||[];",
            " var slot = 3;",
        ],
    )
    def test_embed_code_after_the_text_is_cut(self, code):
        text = "The IMD issued a cyclone warning at 9 a.m. for coastal districts."
        page = _page(
            {
                "@type": "LiveBlogPosting",
                "liveBlogUpdate": [_post("https://a.example/l#1", body=text + code)],
            }
        )
        live = parse_live_blog(page, _EXAMPLE_PAGE)
        assert live is not None
        assert [p.body for p in live.posts] == [text]

    @pytest.mark.parametrize(
        "text",
        [
            "The minister said the function of the panel (set up in 2024) is advisory.",
            "Scores: India 245/6 {provisional}; Pakistan yet to bat.",
            "Officials said var. names in the order were changed, window. shutters closed.",
            "Data {note: provisional} from the census office.",
            "The ratio is a==b in the filing, analysts said.",
            "Let alone = the rest of the squad, the captain was rested.",
            "Score: India{target: 246} after 50 overs, #live {next: 3pm}.",
            "मंत्री ने कहा {अपडेट: जारी} और बैठक #लाइव रही.",
        ],
    )
    def test_prose_that_mentions_code_words_is_kept(self, text):
        page = _page(
            {
                "@type": "LiveBlogPosting",
                "liveBlogUpdate": [_post("https://a.example/l#1", body=text)],
            }
        )
        live = parse_live_blog(page, _EXAMPLE_PAGE)
        assert live is not None
        assert [p.body for p in live.posts] == [text]

    # A selector pattern scanned over the body backtracked from every
    # position: 14 to 17 s for one 64 KiB post of these, measured 2026-11-18,
    # and the regex holds the GIL, so the scraper worker's loop froze with it.
    @pytest.mark.parametrize(
        "unit", ["a.", "a#", "-.", "div.", ".x{", "{width", "function(", "window."]
    )
    def test_adversarial_body_is_scanned_in_linear_time(self, unit):
        body = unit * (64 * 1024 // len(unit))
        page = _page(
            {
                "@type": "LiveBlogPosting",
                "liveBlogUpdate": [_post("https://a.example/l#1", body=body)],
            }
        )
        started = time.perf_counter()
        parse_live_blog(page, _EXAMPLE_PAGE)
        assert time.perf_counter() - started < 1.0

    def test_unparseable_jsonld_is_ignored(self):
        page = '<html><head><script type="application/ld+json">{not json</script></head></html>'
        assert parse_live_blog(page, _EXAMPLE_PAGE) is None


# ---------------------------------------------------------------------------
# The RSS path: one feed entry for a live page yields one item per post
# ---------------------------------------------------------------------------


def _resolve(
    page_html: str | None,
    text: str | None = None,
    *,
    url: str = _PAGE_URL,
    raw_text: str = "Short summary.",
    published_at=None,
):
    from anveshak.scraper import rss as rss_module
    from anveshak.scraper.fetch import FetchedArticle
    from anveshak.scraper.rss import RssItem

    entry = RssItem(url=url, title="Live", raw_text=raw_text, published_at=published_at)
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
        items = _resolve(None, text=None, url="https://a.example/news/story-1")

        assert len(items) == 1
        assert items[0].raw_text == "Short summary."
        assert items[0].body_is_feed_fallback is True

    def test_failed_live_page_fetch_stores_nothing_under_the_page_url(self):
        with patch("anveshak.scraper.rss.log") as log:
            items = _resolve(None, text=None)

        assert items == []
        assert log.warning.call_args.args[0] == "scraper.liveblog_fetch_failed"

    def test_live_page_is_fetched_even_with_a_full_dated_feed_body(self):
        from datetime import UTC, datetime

        items = _resolve(
            _FIXTURE.read_text(encoding="utf-8"),
            raw_text="A feed body long enough to need no fetch. " * 20,
            published_at=datetime(2026, 11, 17, tzinfo=UTC),
        )

        assert len(items) == 11

    def test_live_path_page_without_live_blog_jsonld_is_an_article(self):
        page = _page({"@type": "NewsArticle", "headline": "x"})
        items = _resolve(page, text="An ordinary article body. " * 40)

        assert len(items) == 1 and items[0].url == _PAGE_URL


@pytest.mark.parametrize(
    ("url", "live"),
    [
        ("https://www.bbc.co.uk/hindi/live/cry869y1j9d9t", True),
        ("https://example.com/news/live", True),
        ("https://example.com/news/live-updates-1", False),
        ("https://example.com/articles/x?from=/live/", False),
    ],
)
def test_looks_like_live_page(url: str, live: bool):
    from anveshak.scraper.liveblog import looks_like_live_page

    assert looks_like_live_page(url) is live
