"""What each scrape job records as a source's health (docs/source_health_plan.md).

The write itself, and the transition rules, are pinned against the real
schema in tests/integration. These tests assert which outcome a job hands the
writer for each thing a contact can find, and that a job writes once per
source.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from anveshak.scraper.fetch import FetchedArticle
from anveshak.source_health import HealthOutcome

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

_URL = "https://news.example.com/story"
_ONION = "http://abcdefghijklmnop.onion/post"
_ARTICLE = "Police probe into the Kaziranga collision found the speed limiter removed. " * 4
_PAYWALL_TEXT = (
    "Subscribe to continue reading. This article is for subscribers only. "
    "Already a subscriber? Sign in to read the full story. "
) * 4


def _record(mapping: dict):
    rec = MagicMock()
    rec.__getitem__ = lambda self, key: mapping[key]
    return rec


def _pool(source_url: str) -> MagicMock:
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(
        side_effect=[{"id": "topic-1", "org_id": "org-1"}, {"id": "content-item-1"}]
    )
    conn.fetch = AsyncMock(
        return_value=[
            _record({"id": "src-1", "url_or_handle": source_url, "credibility_score": 0.8})
        ]
    )
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=conn)
    cm.__aexit__ = AsyncMock(return_value=False)
    pool = MagicMock()
    pool.acquire.return_value = cm
    return pool


def _outcomes(recorder: AsyncMock) -> list[HealthOutcome]:
    return [c.args[2] for c in recorder.await_args_list]


async def _scrape_web(fetch_article: AsyncMock) -> int:
    from anveshak.scraper import jobs

    with patch.object(jobs, "fetch_article", new=fetch_article):
        return await jobs.scrape_topic({"db_pool": _pool(_URL), "redis": AsyncMock()}, "t")


@pytest.mark.usefixtures("scrape_direct_article_mode")
class TestWebDirectMode:
    async def test_a_stored_article_is_healthy(self, scraper_health_writes):
        await _scrape_web(AsyncMock(return_value=FetchedArticle(text=_ARTICLE, html=None)))

        assert _outcomes(scraper_health_writes) == [HealthOutcome.healthy()]

    async def test_a_paywalled_page_is_a_soft_failure(self, scraper_health_writes):
        inserted = await _scrape_web(
            AsyncMock(return_value=FetchedArticle(text=_PAYWALL_TEXT, html=None))
        )

        assert inserted == 0
        [outcome] = _outcomes(scraper_health_writes)
        assert outcome.status == "degraded"
        assert not outcome.hard_failure
        assert "paywall" in (outcome.error or "")

    async def test_a_short_page_is_a_soft_failure(self, scraper_health_writes):
        await _scrape_web(AsyncMock(return_value=FetchedArticle(text="Menu Home", html=None)))

        [outcome] = _outcomes(scraper_health_writes)
        assert not outcome.hard_failure
        assert "shorter than" in (outcome.error or "")

    async def test_a_page_with_no_text_is_a_hard_failure(self, scraper_health_writes):
        await _scrape_web(AsyncMock(return_value=FetchedArticle(text=None, html=None)))

        [outcome] = _outcomes(scraper_health_writes)
        assert outcome.hard_failure

    async def test_a_fetch_that_raises_is_a_hard_failure_with_its_reason(
        self, scraper_health_writes
    ):
        await _scrape_web(AsyncMock(side_effect=ConnectionError("connection reset")))

        [outcome] = _outcomes(scraper_health_writes)
        assert outcome.hard_failure
        assert "connection reset" in (outcome.error or "")

    async def test_robots_disallow_is_a_soft_failure(self, scraper_health_writes):
        from anveshak.scraper import jobs

        with patch.object(jobs, "check_robots_allowed", new=AsyncMock(return_value=False)):
            await _scrape_web(AsyncMock())

        [outcome] = _outcomes(scraper_health_writes)
        assert not outcome.hard_failure
        assert "robots.txt" in (outcome.error or "")

    async def test_a_failed_health_write_does_not_fail_the_scrape(self):
        """Health is enrichment: the content is already stored."""
        from anveshak.scraper import health

        with patch.object(health, "record_outcome", new=AsyncMock(side_effect=OSError("db gone"))):
            inserted = await _scrape_web(
                AsyncMock(return_value=FetchedArticle(text=_ARTICLE, html=None))
            )

        assert inserted == 1


class TestWebLinkMode:
    async def _run(self, *, html, links, recorder):
        from anveshak.scraper import jobs

        with (
            patch.object(jobs.settings, "scraper_follow_links", True),
            patch.object(jobs, "check_robots_allowed", new=AsyncMock(return_value=True)),
            patch.object(jobs, "fetch_html", new=AsyncMock(return_value=html)),
            patch.object(jobs, "extract_article_links", new=MagicMock(return_value=links)),
            patch.object(jobs, "_is_url_seen", new=AsyncMock(return_value=True)),
        ):
            await jobs.scrape_topic({"db_pool": _pool(_URL), "redis": AsyncMock()}, "t")
        return _outcomes(recorder)

    async def test_a_source_page_with_links_is_healthy_once(self, scraper_health_writes):
        outcomes = await self._run(
            html="<html>page</html>",
            links=[f"{_URL}/{i}" for i in range(3)],
            recorder=scraper_health_writes,
        )
        assert outcomes == [HealthOutcome.healthy()]

    async def test_a_source_page_that_does_not_load_is_a_hard_failure(self, scraper_health_writes):
        [outcome] = await self._run(html=None, links=[], recorder=scraper_health_writes)
        assert outcome.hard_failure

    async def test_a_source_page_with_no_links_is_a_soft_failure(self, scraper_health_writes):
        [outcome] = await self._run(html="<html/>", links=[], recorder=scraper_health_writes)
        assert not outcome.hard_failure
        assert "links no articles" in (outcome.error or "")


class TestDarkweb:
    async def _run(self, recorder, *, crawler_fails: bool = False, article=None):
        from anveshak.scraper import jobs

        crawler = MagicMock()
        if crawler_fails:
            crawler.return_value.__aenter__ = AsyncMock(side_effect=RuntimeError("no browser"))
        else:
            crawler.return_value.__aenter__ = AsyncMock(return_value=(MagicMock(), MagicMock()))
        crawler.return_value.__aexit__ = AsyncMock(return_value=False)
        article = article or FetchedArticle(text=_ARTICLE, html=None)
        with (
            patch.object(jobs, "create_tor_crawler", new=crawler),
            patch.object(jobs, "fetch_article_via_tor", new=AsyncMock(return_value=article)),
            patch(
                "anveshak.scraper.fetch.fetch_article_over_httpx",
                new=AsyncMock(return_value=article),
            ),
        ):
            await jobs.scrape_darkweb_topic({"db_pool": _pool(_ONION), "redis": AsyncMock()}, "t")
        return _outcomes(recorder)

    async def test_a_stored_onion_page_is_healthy(self, scraper_health_writes):
        assert await self._run(scraper_health_writes) == [HealthOutcome.healthy()]

    async def test_a_short_onion_page_is_a_soft_failure(self, scraper_health_writes):
        [outcome] = await self._run(
            scraper_health_writes, article=FetchedArticle(text="Login", html=None)
        )
        assert not outcome.hard_failure

    async def test_the_fallback_records_each_source_once(self, scraper_health_writes):
        outcomes = await self._run(scraper_health_writes, crawler_fails=True)
        assert outcomes == [HealthOutcome.healthy()]


class TestRss:
    async def _run(self, recorder, stream):
        from anveshak.scraper import jobs

        with (
            patch.object(jobs, "iter_rss_items", new=stream),
            patch.object(jobs, "_store_rss_item", new=AsyncMock(return_value=True)),
        ):
            await jobs.poll_rss_sources({"db_pool": _pool(_URL), "redis": AsyncMock()}, "t")
        return _outcomes(recorder)

    async def test_an_unreadable_feed_is_a_hard_failure_with_its_reason(
        self, scraper_health_writes
    ):
        from anveshak.scraper.rss import FeedUnreadableError

        async def _stream(*args, **kwargs):
            raise FeedUnreadableError("HTTP 503")
            yield  # pragma: no cover

        [outcome] = await self._run(scraper_health_writes, _stream)
        assert outcome == HealthOutcome.hard("HTTP 503")

    async def test_a_feed_failing_after_its_first_item_stays_healthy(self, scraper_health_writes):
        """The feed was reached; a later error is one entry's, and one write is made."""

        async def _stream(*args, **kwargs):
            yield MagicMock(url=f"{_URL}/1")
            raise RuntimeError("entry resolution broke")

        assert await self._run(scraper_health_writes, _stream) == [HealthOutcome.healthy()]

    async def test_a_feed_with_nothing_new_is_healthy(self, scraper_health_writes):
        async def _stream(*args, **kwargs):
            return
            yield  # pragma: no cover

        assert await self._run(scraper_health_writes, _stream) == [HealthOutcome.healthy()]


async def test_record_source_health_swallows_a_failed_write():
    """A health write that fails is logged at WARNING and never raised."""
    from anveshak.scraper import health

    pool = MagicMock()
    pool.acquire.side_effect = OSError("pool closed")
    log = MagicMock()
    with patch.object(health, "log", new=log):
        await health.record_source_health(
            pool,
            {"id": "src-1", "url_or_handle": _URL},
            HealthOutcome.healthy(),
            platform="web",
        )
    assert [c.args[0] for c in log.warning.call_args_list] == ["health.record_failed"]


class TestWebProbeInLinkMode:
    """The probe judges a section page as the scrape does: reachable and linking."""

    async def _probe(self, html):
        from anveshak.scraper import health

        with (
            patch.object(health.settings, "scraper_follow_links", True),
            patch.object(health, "fetch_html", new=AsyncMock(return_value=html)),
            patch.object(
                health,
                "extract_article_links",
                new=MagicMock(return_value=[f"{_URL}/1"] if html and "<a" in html else []),
            ),
            patch.object(health, "fetch_url", new=AsyncMock(side_effect=AssertionError)),
        ):
            return await health.check_web_health(_URL)

    async def test_a_section_page_with_links_is_healthy(self):
        # "create an account" in the nav bar is no paywall on a section page.
        assert await self._probe('<a href="/1">x</a> create an account') == HealthOutcome.healthy()

    async def test_an_unreachable_section_page_is_hard(self):
        assert (await self._probe(None)).hard_failure

    async def test_a_section_page_with_no_links_is_soft(self):
        outcome = await self._probe("<html>nothing here</html>")
        assert outcome.status == "degraded" and not outcome.hard_failure


@pytest.mark.usefixtures("scrape_direct_article_mode")
async def test_a_failed_store_is_not_a_source_failure(scraper_health_writes):
    """Our database failing is not the source failing."""
    from anveshak.scraper import jobs

    with patch.object(jobs, "derive_content", new=MagicMock(side_effect=RuntimeError("db"))):
        await _scrape_web(AsyncMock(return_value=FetchedArticle(text=_ARTICLE, html=None)))

    assert _outcomes(scraper_health_writes) == [HealthOutcome.healthy()]


async def test_a_failed_onion_store_is_not_a_source_failure(scraper_health_writes):
    from anveshak.scraper import jobs

    with patch.object(jobs, "derive_content", new=MagicMock(side_effect=RuntimeError("db"))):
        outcomes = await TestDarkweb()._run(scraper_health_writes)

    assert outcomes == [HealthOutcome.healthy()]


async def test_a_crawler_failing_on_close_does_not_refetch_reached_sources(
    scraper_health_writes,
):
    """The httpx fallback reads only the sources the crawler did not reach."""
    from anveshak.scraper import jobs

    crawler = MagicMock()
    crawler.return_value.__aenter__ = AsyncMock(return_value=(MagicMock(), MagicMock()))
    crawler.return_value.__aexit__ = AsyncMock(side_effect=RuntimeError("close failed"))
    fallback = AsyncMock()
    with (
        patch.object(jobs, "create_tor_crawler", new=crawler),
        patch.object(
            jobs,
            "fetch_article_via_tor",
            new=AsyncMock(return_value=FetchedArticle(text=_ARTICLE, html=None)),
        ),
        patch("anveshak.scraper.fetch.fetch_article_over_httpx", new=fallback),
    ):
        await jobs.scrape_darkweb_topic({"db_pool": _pool(_ONION), "redis": AsyncMock()}, "t")

    fallback.assert_not_awaited()
    assert _outcomes(scraper_health_writes) == [HealthOutcome.healthy()]


class TestPdfSourceInLinkMode:
    """A PDF registered as a source is the document, not a page of links.

    In link mode the source URL was read only for its links, so a PDF source
    was never stored and its health read "links no articles".
    """

    _PDF = "https://www.rbi.org.in/commonman/Upload/English/Notification/PDFs/MC01072021.pdf"

    async def test_a_pdf_source_is_stored_as_the_document(self, scraper_health_writes):
        from anveshak.scraper import jobs

        article = FetchedArticle(text=_ARTICLE, html=None)
        fetch_article = AsyncMock(return_value=article)
        with (
            patch.object(jobs.settings, "scraper_follow_links", True),
            patch.object(jobs.settings, "scraper_default_delay_s", 0),
            patch.object(jobs.settings, "media_download_enabled", False),
            patch.object(jobs, "check_robots_allowed", new=AsyncMock(return_value=True)),
            patch.object(jobs, "fetch_html", new=AsyncMock(side_effect=AssertionError)),
            patch.object(jobs, "fetch_article", new=fetch_article),
        ):
            inserted = await jobs.scrape_topic(
                {"db_pool": _pool(self._PDF), "redis": AsyncMock()}, "t"
            )

        assert inserted == 1
        fetch_article.assert_awaited_once_with(self._PDF)
        assert _outcomes(scraper_health_writes) == [HealthOutcome.healthy()]

    async def test_the_probe_judges_a_pdf_source_by_its_text(self):
        from anveshak.scraper import health

        with (
            patch.object(health.settings, "scraper_follow_links", True),
            patch.object(health, "fetch_html", new=AsyncMock(side_effect=AssertionError)),
            patch.object(health, "fetch_url", new=AsyncMock(return_value=_ARTICLE)),
        ):
            assert await health.check_web_health(self._PDF) == HealthOutcome.healthy()
