"""A PDF URL is read as a PDF, never rendered in the browser.

Crawl4AI renders a PDF as viewer chrome or nothing, and trafilatura finds no
article in either, so a PDF linked from a source page was dropped or stored as
junk. fetch_article is the one fetch for direct web sources, followed links and
RSS entries, so routing there covers all three.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from anveshak.scraper import fetch as fetch_mod
from anveshak.scraper.fetch import (
    BODY_FORMAT_PDF,
    FetchedArticle,
    fetch_article,
    fetch_article_via_tor,
    fetch_article_with_crawler,
)
from anveshak.scraper.metrics import scraper_extractor_used_total
from anveshak.scraper.pdf_extract import PdfDocument
from anveshak.scraper.settings import settings

pytestmark = pytest.mark.unit

PDF_URL = "https://rbi.org.in/Scripts/Circular_42.PDF"
_DOCUMENT = PdfDocument(text="Text of the circular. " * 20, title="RBI Circular 42")


@pytest.fixture(autouse=True)
def _allow_address():
    async def allow(url: str):
        return SimpleNamespace(url=url)

    with patch.object(fetch_mod, "guard_for", return_value=allow):
        yield


def _no_browser():
    """A create_crawler that fails the test if anything opens it."""

    @asynccontextmanager
    async def create_crawler():
        pytest.fail("a PDF URL opened a browser")
        yield

    return create_crawler


def _count(extractor: str) -> float:
    return scraper_extractor_used_total.labels(extractor=extractor)._value.get()


async def test_fetch_article_reads_a_pdf_without_a_browser_or_the_html_path() -> None:
    pdf = AsyncMock(return_value=_DOCUMENT)
    over_httpx = AsyncMock()
    before = _count("pdf")

    with (
        patch.object(fetch_mod, "fetch_pdf_document", new=pdf),
        patch.object(fetch_mod, "create_crawler", new=_no_browser()),
        patch.object(fetch_mod, "fetch_article_over_httpx", new=over_httpx),
    ):
        article = await fetch_article(PDF_URL)

    assert article == FetchedArticle(
        text=_DOCUMENT.text, html=None, title="RBI Circular 42", body_format=BODY_FORMAT_PDF
    )
    pdf.assert_awaited_once()
    assert pdf.call_args.args == (PDF_URL,)
    over_httpx.assert_not_called()
    assert _count("pdf") == before + 1


async def test_a_pdf_that_reads_as_nothing_is_an_empty_article_counted_as_none() -> None:
    before = _count("none")

    with (
        patch.object(fetch_mod, "fetch_pdf_document", new=AsyncMock(return_value=None)),
        patch.object(fetch_mod, "create_crawler", new=_no_browser()),
    ):
        article = await fetch_article(PDF_URL)

    assert article.text is None and article.html is None
    assert _count("none") == before + 1


async def test_a_pdf_url_the_guard_refuses_is_never_fetched() -> None:
    pdf = AsyncMock()

    async def refuse(url: str):
        return None

    with (
        patch.object(fetch_mod, "guard_for", return_value=refuse),
        patch.object(fetch_mod, "fetch_pdf_document", new=pdf),
    ):
        article = await fetch_article(PDF_URL)

    assert article.text is None
    pdf.assert_not_called()


async def test_a_clearnet_pdf_uses_the_configured_proxy_like_any_page() -> None:
    pdf = AsyncMock(return_value=_DOCUMENT)

    with (
        patch.object(settings, "tor_proxy_url", "socks5://tor-proxy:9050"),
        patch.object(fetch_mod, "fetch_pdf_document", new=pdf),
    ):
        await fetch_article(PDF_URL)

    assert pdf.call_args.kwargs["proxy"] == "socks5://tor-proxy:9050"


async def test_fetch_article_with_crawler_does_not_hand_a_pdf_to_the_crawler() -> None:
    crawler = SimpleNamespace(arun=AsyncMock())
    over_httpx = AsyncMock()

    with (
        patch.object(fetch_mod, "fetch_pdf_document", new=AsyncMock(return_value=_DOCUMENT)),
        patch.object(fetch_mod, "fetch_article_over_httpx", new=over_httpx),
    ):
        article = await fetch_article_with_crawler(PDF_URL, crawler)

    crawler.arun.assert_not_called()
    over_httpx.assert_not_called()
    assert article.text == _DOCUMENT.text
    assert article.body_format == BODY_FORMAT_PDF


async def test_an_onion_pdf_is_read_through_the_dark_web_proxy() -> None:
    crawler = SimpleNamespace(arun=AsyncMock())
    pdf = AsyncMock(return_value=_DOCUMENT)

    with patch.object(fetch_mod, "fetch_pdf_document", new=pdf):
        article = await fetch_article_via_tor("http://abcdefgh.onion/leak.pdf", crawler)

    crawler.arun.assert_not_called()
    assert article.body_format == BODY_FORMAT_PDF
    kwargs = pdf.call_args.kwargs
    assert kwargs["proxy"] == settings.darkweb_tor_proxy_url
    assert kwargs["guard"] is fetch_mod.proxied_guard
    assert kwargs["timeout"] == settings.darkweb_request_timeout_s


async def test_a_page_that_is_not_a_pdf_still_goes_to_the_browser() -> None:
    """Characterization: the HTML path is unchanged."""
    page = SimpleNamespace(success=False, html=None, markdown=None)
    crawler = SimpleNamespace(arun=AsyncMock(return_value=page))
    pdf = AsyncMock()
    httpx_article = FetchedArticle(text="Body. " * 50, html="<html></html>")

    with (
        patch.object(fetch_mod, "fetch_pdf_document", new=pdf),
        patch.object(
            fetch_mod, "fetch_article_over_httpx", new=AsyncMock(return_value=httpx_article)
        ),
    ):
        article = await fetch_article_with_crawler("https://example.com/news/story", crawler)

    crawler.arun.assert_awaited_once()
    pdf.assert_not_called()
    assert article is httpx_article
    assert article.body_format is None


def test_body_labels_record_only_what_the_body_has() -> None:
    assert fetch_mod.body_labels(None, BODY_FORMAT_PDF) == {"body_format": "pdf"}
    assert fetch_mod.body_labels("jsonld_free", None) == {"body_extension": "jsonld_free"}
    assert fetch_mod.body_labels(None, None) == {}


def test_every_body_label_is_one_a_rewrite_clears() -> None:
    """reextract drops BODY_LABEL_KEYS before merging, so a key missing there
    would outlive the body it described."""
    assert set(fetch_mod.body_labels("jsonld_free", BODY_FORMAT_PDF)) == set(
        fetch_mod.BODY_LABEL_KEYS
    )


def test_a_pdf_link_is_followed() -> None:
    html = '<a href="/docs/annual-report.pdf">Annual report</a><a href="/logo.png">x</a>'
    with patch.object(settings, "scraper_follow_same_domain", True):
        links = fetch_mod.extract_article_links(html, "https://example.com/press")
    assert links == ["https://example.com/docs/annual-report.pdf"]
