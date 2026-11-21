"""Every writer of a fetched page body applies one gate: body_gate.judge_page_body.

RSS had a paywall and minimum-length gate of its own, and the web-crawl and
darkweb writers stored whatever the fetch returned, so a walled teaser reached
the table from them unchallenged.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from anveshak.quality_settings import QualitySettings
from anveshak.scraper.body_gate import (
    REFUSED_FETCH_FAILED,
    REFUSED_PAYWALL,
    REFUSED_TOO_SHORT,
    judge_page_body,
)
from anveshak.scraper.fetch import FetchedArticle, extract_article
from anveshak.scraper.settings import settings

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("scraper_health_writes")]

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "article_extraction"
_URL = "https://www.thehindu.com/news/national/article71714398.ece"
_ARTICLE = "Police probe into the Kaziranga collision found the speed limiter removed. " * 4
_PAYWALL_TEXT = (
    "Subscribe to continue reading. This article is for subscribers only. "
    "Already a subscriber? Sign in to read the full story. "
) * 4


def _render(name: str) -> FetchedArticle:
    html = (_FIXTURES / name).read_text(encoding="utf-8")
    extracted = extract_article(html, _URL)
    return FetchedArticle(text=extracted.text, html=html, title=extracted.title)


class TestJudgePageBody:
    def test_an_article_passes_as_its_stripped_text(self):
        body, reason = judge_page_body(
            FetchedArticle(text=f"  {_ARTICLE}\n", html=None), _URL, min_chars=200
        )

        assert (body, reason) == (_ARTICLE.strip(), None)

    @pytest.mark.parametrize("text", [None, "", "   \n"])
    def test_no_text_is_refused_as_no_text(self, text):
        assert judge_page_body(FetchedArticle(text=text, html=None), _URL, min_chars=200) == (
            None,
            REFUSED_FETCH_FAILED,
        )

    def test_a_body_under_the_minimum_is_refused(self):
        article = FetchedArticle(text="x" * 199, html=None)

        assert judge_page_body(article, _URL, min_chars=200) == (None, REFUSED_TOO_SHORT)
        assert judge_page_body(article, _URL, min_chars=199)[1] is None

    def test_paywall_wording_is_refused(self):
        article = FetchedArticle(text=_PAYWALL_TEXT, html=None)

        assert judge_page_body(article, _URL, min_chars=200) == (None, REFUSED_PAYWALL)

    @pytest.mark.parametrize("name", ["hindu_premium.html", "hindu_metered.html"])
    def test_a_page_declaring_a_wall_is_refused(self, name):
        assert judge_page_body(_render(name), _URL, min_chars=200) == (None, REFUSED_PAYWALL)

    def test_a_free_page_passes(self):
        body, reason = judge_page_body(_render("hindu_free.html"), _URL, min_chars=200)

        assert reason is None
        assert body is not None and len(body) > 3000

    def test_without_the_paywall_checks_only_the_length_is_judged(self):
        """The darkweb writers: forum boilerplate has not been measured against them."""
        walled = _render("hindu_premium.html")

        assert judge_page_body(walled, _URL, min_chars=200, paywall=False)[1] is None
        assert judge_page_body(
            FetchedArticle(text=_PAYWALL_TEXT, html=None), _URL, min_chars=200, paywall=False
        ) == (_PAYWALL_TEXT.strip(), None)
        assert judge_page_body(
            FetchedArticle(text="short", html=None), _URL, min_chars=200, paywall=False
        ) == (None, REFUSED_TOO_SHORT)


class TestThresholdInvariants:
    # The shortest text with content_min_words words: one-letter words, one space apart.
    @staticmethod
    def _word_floor_chars() -> int:
        return 2 * QualitySettings().content_min_words - 1

    def test_the_web_minimum_refuses_more_than_the_quality_word_floor(self):
        """Otherwise the gate is dead code behind the quality verdict."""
        assert settings.scraper_page_body_min_chars > self._word_floor_chars()

    def test_the_darkweb_minimum_refuses_more_than_the_quality_word_floor(self):
        assert settings.darkweb_page_body_min_chars > self._word_floor_chars()


# ---------------------------------------------------------------------------
# The writers: a refused body is logged and nothing is stored
# ---------------------------------------------------------------------------


def _record(mapping: dict):
    rec = MagicMock()
    rec.__getitem__ = lambda self, key: mapping[key]
    return rec


def _pool(conn: AsyncMock):
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=conn)
    cm.__aexit__ = AsyncMock(return_value=False)
    pool = MagicMock()
    pool.acquire.return_value = cm
    return pool


def _conn(source_url: str) -> AsyncMock:
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(
        side_effect=[{"id": "topic-1", "org_id": "org-1"}, {"id": "content-item-1"}]
    )
    conn.fetch = AsyncMock(
        return_value=[
            _record({"id": "src-1", "url_or_handle": source_url, "credibility_score": 0.8})
        ]
    )
    return conn


async def _scrape_web(article: FetchedArticle):
    from anveshak.scraper import jobs

    conn = _conn(_URL)
    log = MagicMock()
    with (
        patch.object(jobs, "fetch_article", new=AsyncMock(return_value=article)),
        patch.object(jobs, "log", new=log),
    ):
        inserted = await jobs.scrape_topic({"db_pool": _pool(conn), "redis": AsyncMock()}, "t")
    return inserted, conn, log


async def _scrape_onion(article: FetchedArticle):
    from anveshak.scraper import jobs

    conn = _conn("http://abcdefghijklmnop.onion/post")
    crawler = MagicMock()
    crawler.return_value.__aenter__ = AsyncMock(return_value=(MagicMock(), MagicMock()))
    crawler.return_value.__aexit__ = AsyncMock(return_value=False)
    log = MagicMock()
    with (
        patch.object(jobs, "create_tor_crawler", new=crawler),
        patch.object(jobs, "fetch_article_via_tor", new=AsyncMock(return_value=article)),
        patch.object(jobs, "log", new=log),
    ):
        inserted = await jobs.scrape_darkweb_topic(
            {"db_pool": _pool(conn), "redis": AsyncMock()}, "t"
        )
    return inserted, conn, log


def _refusals(log) -> list[dict]:
    return [c.kwargs for c in log.info.call_args_list if c.args[0] == "scraper.body_refused"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("scrape_direct_article_mode")
class TestWriters:
    async def test_a_walled_web_page_is_logged_and_not_stored(self):
        inserted, conn, log = await _scrape_web(_render("hindu_metered.html"))

        assert inserted == 0
        assert conn.fetchrow.await_count == 1  # the topic lookup, no insert
        assert _refusals(log) == [{"url": _URL, "reason": REFUSED_PAYWALL, "writer": "web"}]

    async def test_a_short_web_page_is_refused(self):
        inserted, _, log = await _scrape_web(FetchedArticle(text="Menu Home Login", html=None))

        assert inserted == 0
        assert [r["reason"] for r in _refusals(log)] == [REFUSED_TOO_SHORT]

    async def test_a_web_article_is_stored(self):
        inserted, conn, log = await _scrape_web(FetchedArticle(text=_ARTICLE, html=None))

        assert inserted == 1
        assert conn.fetchrow.await_args_list[1].args[4] == _ARTICLE.strip()
        assert _refusals(log) == []

    async def test_an_onion_page_is_judged_on_length_only(self):
        inserted, _, log = await _scrape_onion(FetchedArticle(text=_PAYWALL_TEXT, html=None))

        assert inserted == 1
        assert _refusals(log) == []
        skipped = [c.kwargs for c in log.info.call_args_list if c.args[0] == "feature.disabled"]
        assert [s["feature"] for s in skipped] == ["darkweb_paywall_gate"]

    async def test_a_short_onion_page_is_refused(self):
        inserted, _, log = await _scrape_onion(FetchedArticle(text="Login", html=None))

        assert inserted == 0
        assert _refusals(log) == [
            {
                "url": "http://abcdefghijklmnop.onion/post",
                "reason": REFUSED_TOO_SHORT,
                "writer": "darkweb",
            }
        ]
