"""Which extractor produces the stored body, and in what order.

One crawler.arun() yields the rendered HTML and Crawl4AI's markdown. The body
comes from trafilatura over that HTML first, Crawl4AI's pruned fit_markdown
second, and the guarded httpx path last. raw_markdown, the whole page as text,
is never the body: it is what made clusters form per outlet.
"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from anveshak.scraper import fetch as fetch_mod
from anveshak.scraper.fetch import FetchedArticle, fetch_article_with_crawler
from anveshak.scraper.metrics import scraper_extractor_used_total

pytestmark = pytest.mark.unit

URL = "https://indianexpress.com/article/india/kaziranga-crash-assam-police-speed-limiter-removed-10963430/"
FIXTURE = (
    Path(__file__).resolve().parents[1] / "fixtures" / "article_extraction" / "ie_kaziranga.html"
)
RAW_MARKDOWN = "_Sections_\n" + "Home India World Sports Opinion Trending ePaper\n" * 40
FIT_MARKDOWN = (
    "A live blog entry about the Kaziranga crash that trafilatura cannot read as an article. " * 3
)


def _result(*, html: str | None, fit: str | None = FIT_MARKDOWN, success: bool = True):
    return SimpleNamespace(
        success=success,
        html=html,
        markdown=SimpleNamespace(raw_markdown=RAW_MARKDOWN, fit_markdown=fit),
    )


def _crawler(result) -> SimpleNamespace:
    return SimpleNamespace(arun=AsyncMock(return_value=result))


def _count(extractor: str) -> float:
    return scraper_extractor_used_total.labels(extractor=extractor)._value.get()


@pytest.fixture(autouse=True)
def _allow_address():
    async def allow(url: str):
        return SimpleNamespace(url=url)

    with patch.object(fetch_mod, "guard_for", return_value=allow):
        yield


async def test_trafilatura_over_rendered_html_comes_first() -> None:
    html = FIXTURE.read_text(encoding="utf-8")
    before = _count("trafilatura")
    with patch.object(fetch_mod, "fetch_article_over_httpx", new_callable=AsyncMock) as httpx:
        article = await fetch_article_with_crawler(URL, _crawler(_result(html=html)))

    httpx.assert_not_called()
    assert article.text is not None
    assert article.text.startswith("Police probe into the Kaziranga collision")
    assert article.title == "Kaziranga crash: Speed limiter removed to make more trips, police find"
    assert article.html == html
    assert _count("trafilatura") == before + 1


async def test_pruned_markdown_when_trafilatura_finds_no_article() -> None:
    html = "<html><head><title>Live: Kaziranga crash</title></head><body><nav>x</nav></body></html>"
    before = _count("pruned_markdown")
    with (
        patch.object(fetch_mod, "fetch_article_over_httpx", new_callable=AsyncMock) as httpx,
        patch.object(fetch_mod.log, "info") as log_info,
    ):
        article = await fetch_article_with_crawler(URL, _crawler(_result(html=html)))

    httpx.assert_not_called()
    assert article.text == FIT_MARKDOWN.strip()
    assert article.title == "Live: Kaziranga crash"
    assert _count("pruned_markdown") == before + 1
    events = [c.args[0] for c in log_info.call_args_list]
    assert "scraper.extractor_fallback" in events


async def test_httpx_path_when_the_browser_yields_nothing_usable() -> None:
    fallback = FetchedArticle(text="Body from the guarded httpx path.", html="<html/>", title="T")
    with (
        patch.object(
            fetch_mod, "fetch_article_over_httpx", new_callable=AsyncMock, return_value=fallback
        ) as httpx,
        patch.object(fetch_mod.log, "info") as log_info,
    ):
        article = await fetch_article_with_crawler(URL, _crawler(_result(html=None, fit=None)))

    httpx.assert_awaited_once_with(URL)
    assert article is fallback
    reasons = [
        c.kwargs.get("reason")
        for c in log_info.call_args_list
        if c.args and c.args[0] == "scraper.extractor_fallback"
    ]
    assert reasons


async def test_httpx_path_when_the_browser_raises() -> None:
    fallback = FetchedArticle(text="Body from the guarded httpx path.", html=None)
    crawler = SimpleNamespace(arun=AsyncMock(side_effect=RuntimeError("browser gone")))
    with patch.object(
        fetch_mod, "fetch_article_over_httpx", new_callable=AsyncMock, return_value=fallback
    ):
        article = await fetch_article_with_crawler(URL, crawler)
    assert article is fallback


@pytest.mark.parametrize("fit", [None, "", "short"])
async def test_raw_markdown_is_never_the_body(fit: str | None) -> None:
    empty = FetchedArticle(text=None, html=None)
    with patch.object(
        fetch_mod, "fetch_article_over_httpx", new_callable=AsyncMock, return_value=empty
    ):
        article = await fetch_article_with_crawler(URL, _crawler(_result(html="<html/>", fit=fit)))
    assert article.text is None or "_Sections_" not in article.text


async def test_failed_result_is_not_read() -> None:
    empty = FetchedArticle(text=None, html=None)
    html = FIXTURE.read_text(encoding="utf-8")
    with patch.object(
        fetch_mod, "fetch_article_over_httpx", new_callable=AsyncMock, return_value=empty
    ) as httpx:
        await fetch_article_with_crawler(URL, _crawler(_result(html=html, success=False)))
    httpx.assert_awaited_once()


async def test_httpx_path_extracts_with_the_same_function() -> None:
    html = FIXTURE.read_text(encoding="utf-8")
    before = _count("httpx_trafilatura")
    with patch.object(fetch_mod, "fetch_text", new_callable=AsyncMock, return_value=html):
        article = await fetch_mod.fetch_article_over_httpx(URL)
    assert article.text is not None
    assert article.text.startswith("Police probe into the Kaziranga collision")
    assert article.title == "Kaziranga crash: Speed limiter removed to make more trips, police find"
    assert _count("httpx_trafilatura") == before + 1


async def test_nothing_extracted_counts_none() -> None:
    before = _count("none")
    with patch.object(fetch_mod, "fetch_text", new_callable=AsyncMock, return_value=None):
        article = await fetch_mod.fetch_article_over_httpx(URL)
    assert article.text is None
    assert _count("none") == before + 1


async def test_refused_address_is_never_fetched() -> None:
    async def refuse(url: str):
        return None

    crawler = _crawler(_result(html="<html/>"))
    with patch.object(fetch_mod, "guard_for", return_value=refuse):
        article = await fetch_article_with_crawler(URL, crawler)
    crawler.arun.assert_not_called()
    assert article.text is None


async def test_onion_fetch_uses_the_same_order() -> None:
    html = FIXTURE.read_text(encoding="utf-8")
    with patch.object(fetch_mod, "fetch_article_over_httpx", new_callable=AsyncMock) as httpx:
        article = await fetch_mod.fetch_article_via_tor(
            "http://abcdefghijklmnop.onion/post", _crawler(_result(html=html))
        )
    httpx.assert_not_called()
    assert article.text is not None
    assert article.text.startswith("Police probe into the Kaziranga collision")
    assert article.title is not None


async def test_onion_fetch_refuses_clearnet() -> None:
    with pytest.raises(ValueError):
        await fetch_mod.fetch_article_via_tor("https://example.com", None)


def test_shared_crawler_config_carries_a_pruning_filter() -> None:
    # Importing crawl4ai calls load_dotenv(), which copies the developer's .env
    # into os.environ and changes what every later test's settings read.
    with patch.dict(os.environ):
        run_cfg = fetch_mod._article_run_config(page_timeout_ms=1000)
    generator = run_cfg.markdown_generator
    assert type(generator.content_filter).__name__ == "PruningContentFilter"


async def test_onion_without_a_proxy_is_refused_not_fetched_direct() -> None:
    with (
        patch.object(fetch_mod.settings, "tor_proxy_url", ""),
        patch.object(fetch_mod, "fetch_text", new_callable=AsyncMock) as fetch_text,
    ):
        article = await fetch_mod.fetch_article_over_httpx(
            "http://abcdefghijklmnop.onion/post", proxy_url=""
        )
    fetch_text.assert_not_called()
    assert article.text is None


async def test_oversized_document_is_not_parsed() -> None:
    huge = "<html><body>" + "<p>x</p>" * (fetch_mod._MAX_DOCUMENT_BYTES // 8 + 1) + "</body></html>"
    with patch.object(fetch_mod, "extract_article") as extract:
        extracted = await fetch_mod._extract_off_loop(huge, URL)
    extract.assert_not_called()
    assert extracted.text is None
