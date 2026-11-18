"""fetch_article: a browser of its own per article, within a bounded budget.

The Hindu walls every free article after the second one a browser session
reads, so no browser is shared across articles. Each article then pays for a
browser start, which is bounded apart from the page so a slow start never
eats the httpx fallback's time.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from anveshak.scraper import fetch as fetch_mod
from anveshak.scraper.fetch import FetchedArticle, article_fetch_budget_s, fetch_article
from anveshak.scraper.settings import settings

pytestmark = pytest.mark.unit

URL = "https://indianexpress.com/article/india/kaziranga-crash-10963430/"
_HTML = (
    Path(__file__).resolve().parents[1] / "fixtures" / "article_extraction" / "ie_kaziranga.html"
).read_text(encoding="utf-8")
_HTTPX = FetchedArticle(text="Body read over the guarded httpx path. " * 10, html=None)


def _page(html: str = _HTML) -> SimpleNamespace:
    return SimpleNamespace(success=True, html=html, markdown=None)


@pytest.fixture(autouse=True)
def _allow_address():
    async def allow(url: str):
        return SimpleNamespace(url=url)

    with patch.object(fetch_mod, "guard_for", return_value=allow):
        yield


def _crawlers(*, arun=None, enter_error=None, exit_error=None):
    """A create_crawler stand-in that records every browser it opens."""
    opened: list[SimpleNamespace] = []

    @asynccontextmanager
    async def create_crawler():
        if enter_error is not None:
            raise enter_error
        crawler = SimpleNamespace(arun=arun or AsyncMock(return_value=_page()))
        opened.append(crawler)
        yield crawler, None
        if exit_error is not None:
            raise exit_error

    return create_crawler, opened


async def test_each_article_gets_a_browser_of_its_own() -> None:
    create_crawler, opened = _crawlers()

    with patch.object(fetch_mod, "create_crawler", new=create_crawler):
        first = await fetch_article(URL)
        second = await fetch_article(URL + "?second")

    assert len(opened) == 2
    assert opened[0] is not opened[1]
    assert first.text and second.text


async def test_a_browser_that_cannot_start_is_logged_as_an_error_and_httpx_reads_the_page() -> None:
    create_crawler, _ = _crawlers(enter_error=RuntimeError("Chromium not found"))
    log = MagicMock()

    with (
        patch.object(fetch_mod, "create_crawler", new=create_crawler),
        patch.object(fetch_mod, "fetch_article_over_httpx", new=AsyncMock(return_value=_HTTPX)),
        patch.object(fetch_mod, "log", new=log),
    ):
        article = await fetch_article(URL)

    assert article == _HTTPX
    assert [c.args[0] for c in log.error.call_args_list] == ["scraper.browser_launch_failed"]


async def test_a_browser_that_hangs_still_leaves_the_httpx_path_its_time() -> None:
    async def hang(**_kwargs):
        await asyncio.sleep(3600)

    create_crawler, _ = _crawlers(arun=hang)
    httpx = AsyncMock(return_value=_HTTPX)

    with (
        patch.object(fetch_mod, "create_crawler", new=create_crawler),
        patch.object(fetch_mod, "fetch_article_over_httpx", new=httpx),
        patch.object(settings, "scraper_browser_launch_timeout_s", 0),
        patch.object(settings, "scraper_request_timeout_s", 1),
    ):
        article = await asyncio.wait_for(fetch_article(URL), timeout=article_fetch_budget_s())

    assert article == _HTTPX
    httpx.assert_awaited_once_with(URL)


async def test_an_article_read_before_the_browser_failed_to_close_is_kept() -> None:
    create_crawler, _ = _crawlers(exit_error=RuntimeError("browser already closed"))
    httpx = AsyncMock(return_value=_HTTPX)

    with (
        patch.object(fetch_mod, "create_crawler", new=create_crawler),
        patch.object(fetch_mod, "fetch_article_over_httpx", new=httpx),
    ):
        article = await fetch_article(URL)

    assert article.html == _HTML
    httpx.assert_not_awaited()


def test_the_budget_covers_a_browser_start_a_page_and_the_httpx_fallback() -> None:
    """Threshold invariant: the outer bound in scrape_topic never cuts the inner two short."""
    assert article_fetch_budget_s() > (
        settings.scraper_browser_launch_timeout_s + 2 * settings.scraper_request_timeout_s
    )
