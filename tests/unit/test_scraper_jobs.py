"""Unit tests for scraper ARQ jobs — scrape_topic and media URL extraction.

pytest.mark.unit — no external dependencies, no DB, no network.
"""

import dataclasses
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from anveshak.scraper.fetch import FetchedArticle
from anveshak.scraper.jobs import _extract_media_urls, scrape_topic

pytestmark = pytest.mark.usefixtures("scraper_health_writes")

# ---------------------------------------------------------------------------
# _extract_media_urls — pure function tests (no mocks needed)
# ---------------------------------------------------------------------------


class TestExtractMediaUrls:
    """Tests for _extract_media_urls HTML parser."""

    @pytest.mark.unit
    def test_absolute_and_relative(self):
        """Mix of absolute and relative src attributes resolved correctly."""
        html = (
            '<img src="https://cdn.example.com/photo.jpg">'
            '<img src="/images/logo.png">'
            '<img src="assets/pic.webp">'
        )
        urls = _extract_media_urls(html, "https://example.com/page/article")
        assert urls[0] == "https://cdn.example.com/photo.jpg"
        assert urls[1] == "https://example.com/images/logo.png"
        assert urls[2] == "https://example.com/page/assets/pic.webp"
        assert len(urls) == 3

    @pytest.mark.unit
    def test_caps_at_20(self):
        """30 images → only first 20 returned."""
        tags = "".join(f'<img src="/img/{i}.jpg">' for i in range(30))
        urls = _extract_media_urls(tags, "https://example.com")
        assert len(urls) == 20

    @pytest.mark.unit
    def test_skips_data_uris(self):
        """data: scheme URLs not included."""
        html = '<img src="data:image/png;base64,iVBOR..."><img src="https://example.com/real.jpg">'
        urls = _extract_media_urls(html, "https://example.com")
        assert len(urls) == 1
        assert "real.jpg" in urls[0]

    @pytest.mark.unit
    def test_handles_video_source_tags(self):
        """<video><source src="..."></video> extracted."""
        html = (
            '<video><source src="https://cdn.example.com/clip.mp4" type="video/mp4"></video>'
            '<video src="https://cdn.example.com/intro.webm"></video>'
        )
        urls = _extract_media_urls(html, "https://example.com")
        assert len(urls) == 2
        assert "clip.mp4" in urls[0]
        assert "intro.webm" in urls[1]

    @pytest.mark.unit
    def test_data_src_fallback(self):
        """data-src and data-lazy-src attributes are also extracted."""
        html = '<img data-src="https://example.com/lazy.jpg">'
        urls = _extract_media_urls(html, "https://example.com")
        assert len(urls) == 1
        assert "lazy.jpg" in urls[0]

    @pytest.mark.unit
    def test_empty_html(self):
        urls = _extract_media_urls("", "https://example.com")
        assert urls == []


# ---------------------------------------------------------------------------
# scrape_topic — async job tests (mock DB + fetch)
# ---------------------------------------------------------------------------


# The rest of a fetched article. The writers store a page body only past
# scraper_page_body_min_chars, so a one-line body is refused before the
# behaviour a test is about.
_ARTICLE_TAIL = (
    "Officials said the investigation would continue through the week, and that "
    "statements from witnesses at the scene had been recorded by the local police. "
    "A detailed report is expected to be submitted to the district administration."
)


def _make_fake_record(mapping: dict):
    """Create a dict-like object that supports record['key'] access."""
    rec = MagicMock()
    rec.__getitem__ = lambda self, key: mapping[key]
    rec.keys = lambda: mapping.keys()
    return rec


def _make_pool_mock(conn: AsyncMock):
    """Create an asyncpg.Pool mock where acquire() returns an async context manager.

    asyncpg's pool.acquire() returns a PoolAcquireContext (async ctx manager),
    NOT a coroutine. The mock must replicate: `async with pool.acquire() as conn`.
    """
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=conn)
    cm.__aexit__ = AsyncMock(return_value=False)

    pool = MagicMock()
    pool.acquire.return_value = cm
    return pool


@pytest.mark.usefixtures("scrape_direct_article_mode")
class TestScrapeTopic:
    """Tests for the scrape_topic ARQ job function."""

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_returns_zero_when_topic_not_found(self):
        """Topic doesn't exist → returns 0."""
        mock_conn = AsyncMock()
        mock_conn.fetchrow = AsyncMock(return_value=None)
        mock_conn.fetch = AsyncMock(return_value=[])

        mock_pool = _make_pool_mock(mock_conn)
        ctx = {"db_pool": mock_pool, "redis": AsyncMock()}
        result = await scrape_topic(ctx, "nonexistent-topic-id")
        assert result == 0

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_returns_zero_when_no_sources(self):
        """Topic exists but no sources → returns 0."""
        mock_conn = AsyncMock()
        mock_conn.fetchrow = AsyncMock(return_value={"id": "topic-1", "org_id": "org-1"})
        mock_conn.fetch = AsyncMock(return_value=[])

        mock_pool = _make_pool_mock(mock_conn)
        ctx = {"db_pool": mock_pool, "redis": AsyncMock()}
        result = await scrape_topic(ctx, "topic-1")
        assert result == 0

    @pytest.mark.unit
    @pytest.mark.asyncio
    @patch("anveshak.scraper.jobs.fetch_article", new_callable=AsyncMock)
    async def test_the_source_url_is_fetched_with_fetch_article(self, mock_fetch_url):
        """fetch_article, a browser per article; see test_fetch_article_browser.py."""
        mock_fetch_url.return_value = FetchedArticle(
            text="Fallback article content for testing purposes. " + _ARTICLE_TAIL, html=None
        )

        source = _make_fake_record(
            {
                "id": "src-1",
                "url_or_handle": "https://example.com/article",
                "credibility_score": 0.8,
            }
        )

        mock_conn = AsyncMock()
        call_count = {"n": 0}

        async def _fetchrow_side_effect(*args, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                return {"id": "topic-1", "org_id": "org-1"}  # topic lookup
            # insert returns a row (new insert)
            return {"id": "content-item-1"}

        mock_conn.fetchrow = AsyncMock(side_effect=_fetchrow_side_effect)
        mock_conn.fetch = AsyncMock(return_value=[source])

        mock_pool = _make_pool_mock(mock_conn)
        ctx = {"db_pool": mock_pool, "redis": AsyncMock()}
        result = await scrape_topic(ctx, "topic-1")

        mock_fetch_url.assert_called_once_with("https://example.com/article")
        assert result == 1

    @pytest.mark.unit
    @pytest.mark.asyncio
    @patch("anveshak.scraper.jobs.fetch_article", new_callable=AsyncMock)
    async def test_dedup_via_content_hash(self, mock_fetch_url):
        """ON CONFLICT DO NOTHING → counter not incremented on duplicate."""

        mock_fetch_url.return_value = FetchedArticle(
            text="Duplicate article content. " + _ARTICLE_TAIL, html=None
        )

        source = _make_fake_record(
            {
                "id": "src-1",
                "url_or_handle": "https://example.com/dupe",
                "credibility_score": 0.7,
            }
        )

        mock_conn = AsyncMock()
        call_count = {"n": 0}

        async def _fetchrow_side_effect(*args, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                return {"id": "topic-1", "org_id": "org-1"}  # topic lookup
            # Insert returns None (ON CONFLICT DO NOTHING — duplicate)
            return None

        mock_conn.fetchrow = AsyncMock(side_effect=_fetchrow_side_effect)
        mock_conn.fetch = AsyncMock(return_value=[source])

        mock_pool = _make_pool_mock(mock_conn)
        ctx = {"db_pool": mock_pool, "redis": AsyncMock()}
        result = await scrape_topic(ctx, "topic-1")

        # Duplicate → counter stays at 0
        assert result == 0


class TestLanguageDetection:
    """Tests for scraper language detection (not hardcoded 'en')."""

    @pytest.mark.unit
    @pytest.mark.asyncio
    @patch("anveshak.scraper.jobs.check_robots_allowed", new_callable=AsyncMock, return_value=True)
    @patch("anveshak.scraper.jobs.fetch_article", new_callable=AsyncMock)
    @patch("anveshak.scraper.derive.detect_language")
    async def test_language_detected_not_hardcoded(
        self,
        mock_detect,
        mock_fetch_url,
        mock_robots,
    ):
        """Language should be detected from text, not hardcoded to 'en'."""

        mock_fetch_url.return_value = FetchedArticle(
            text=(
                "Ceci est un article en français avec suffisamment de texte. "
                "Les enquêteurs ont entendu plusieurs témoins sur place, et un rapport "
                "détaillé doit être remis à la préfecture avant la fin de la semaine. "
                "La mairie a annoncé une réunion publique pour informer les habitants."
            ),
            html=None,
        )
        mock_detect.return_value = "fr"

        source = _make_fake_record(
            {
                "id": "src-1",
                "url_or_handle": "https://example.fr/article",
                "credibility_score": 0.8,
            }
        )

        mock_conn = AsyncMock()
        call_count = {"n": 0}

        async def _fetchrow_side_effect(*args, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                return {"id": "topic-1", "org_id": "org-1"}
            return {"id": "content-item-1"}

        mock_conn.fetchrow = AsyncMock(side_effect=_fetchrow_side_effect)
        mock_conn.fetch = AsyncMock(return_value=[source])

        mock_pool = _make_pool_mock(mock_conn)
        ctx = {"db_pool": mock_pool, "redis": AsyncMock()}

        with (
            patch("anveshak.scraper.jobs.asyncio.sleep", new_callable=AsyncMock),
            patch("anveshak.scraper.jobs.settings") as mock_settings,
        ):
            mock_settings.scraper_default_delay_s = 0
            mock_settings.scraper_concurrency = 5
            mock_settings.scraper_request_timeout_s = 30
            mock_settings.media_download_enabled = False
            mock_settings.scraper_follow_links = False
            mock_settings.scraper_page_body_min_chars = 200
            mock_settings.respect_robots_txt = True

            await scrape_topic(ctx, "topic-1")

            mock_detect.assert_called_once()
            # Verify the INSERT got "fr" not "en"
            insert_call = mock_conn.fetchrow.call_args_list[1]
            # SQL_INSERT_CONTENT language param is at index 6 (0-based in args)
            insert_args = insert_call[0]
            lang_arg = insert_args[6]  # $7 = language
            assert lang_arg == "fr", f"Expected 'fr', got '{lang_arg}'"


class TestSourcePageNotStored:
    """Change 1: source page should NOT be stored as content when follow_links=True."""

    @pytest.mark.unit
    @pytest.mark.asyncio
    @patch("anveshak.scraper.jobs.check_robots_allowed", new_callable=AsyncMock, return_value=True)
    @patch("anveshak.scraper.jobs.fetch_html", new_callable=AsyncMock)
    @patch("anveshak.scraper.jobs.extract_article_links")
    @patch("anveshak.scraper.jobs.fetch_article", new_callable=AsyncMock)
    async def test_source_page_not_inserted_when_follow_links(
        self,
        mock_fetch_article,
        mock_extract,
        mock_fetch_html,
        mock_robots,
    ):
        """When follow_links=True, _insert_content is only called for article links."""
        # Source page HTML returns one article link
        mock_fetch_html.return_value = "<html><a href='/article1'>Art</a></html>"
        mock_extract.return_value = ["https://example.com/article1"]

        # Article link fetch returns content
        mock_fetch_article.return_value = FetchedArticle(
            text="Real article content about defence operations in the region. " + _ARTICLE_TAIL,
            html=None,
        )

        source = _make_fake_record(
            {
                "id": "src-1",
                "url_or_handle": "https://example.com",
                "credibility_score": 0.8,
            }
        )

        mock_conn = AsyncMock()
        call_count = {"n": 0}

        async def _fetchrow_side_effect(*args, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                return {"id": "topic-1", "org_id": "org-1"}  # topic lookup
            return {"id": "content-item-1"}  # article insert

        mock_conn.fetchrow = AsyncMock(side_effect=_fetchrow_side_effect)
        mock_conn.fetch = AsyncMock(return_value=[source])

        mock_pool = _make_pool_mock(mock_conn)
        mock_redis = AsyncMock()
        mock_redis.get = AsyncMock(return_value=None)  # URL not seen
        mock_redis.set = AsyncMock()
        ctx = {"db_pool": mock_pool, "redis": mock_redis}

        with patch("anveshak.scraper.jobs.settings") as mock_settings:
            mock_settings.scraper_concurrency = 5
            mock_settings.scraper_request_timeout_s = 30
            mock_settings.scraper_default_delay_s = 0
            mock_settings.media_download_enabled = False
            mock_settings.scraper_follow_links = True
            mock_settings.scraper_page_body_min_chars = 200
            mock_settings.respect_robots_txt = True
            mock_settings.scraper_url_seen_enabled = True
            mock_settings.scraper_url_seen_ttl_s = 86400
            mock_settings.scraper_per_domain_delay_s = 0
            mock_settings.scraper_per_domain_jitter_s = 0

            result = await scrape_topic(ctx, "topic-1")

        # _insert_content called once (for the article link), not for the homepage
        assert result == 1
        # fetch_article called only for the article link, NOT for homepage
        mock_fetch_article.assert_called_once()
        call_url = mock_fetch_article.call_args[0][0]
        assert call_url == "https://example.com/article1"
        # fetch_html called for the source page (link discovery)
        mock_fetch_html.assert_called_once_with("https://example.com")

    @pytest.mark.unit
    @pytest.mark.asyncio
    @patch("anveshak.scraper.jobs.check_robots_allowed", new_callable=AsyncMock, return_value=True)
    @patch("anveshak.scraper.jobs.fetch_article", new_callable=AsyncMock)
    async def test_source_page_stored_when_follow_links_false(
        self,
        mock_fetch_url,
        mock_robots,
    ):
        """When follow_links=False, source URL IS the content (existing behavior)."""
        mock_fetch_url.return_value = FetchedArticle(
            text="Direct article content for testing. " + _ARTICLE_TAIL, html=None
        )

        source = _make_fake_record(
            {
                "id": "src-1",
                "url_or_handle": "https://example.com/specific-article",
                "credibility_score": 0.8,
            }
        )

        mock_conn = AsyncMock()
        call_count = {"n": 0}

        async def _fetchrow_side_effect(*args, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                return {"id": "topic-1", "org_id": "org-1"}
            return {"id": "content-item-1"}

        mock_conn.fetchrow = AsyncMock(side_effect=_fetchrow_side_effect)
        mock_conn.fetch = AsyncMock(return_value=[source])

        mock_pool = _make_pool_mock(mock_conn)
        ctx = {"db_pool": mock_pool, "redis": AsyncMock()}

        with (
            patch("anveshak.scraper.jobs.asyncio.sleep", new_callable=AsyncMock),
            patch("anveshak.scraper.jobs.settings") as mock_settings,
        ):
            mock_settings.scraper_default_delay_s = 0
            mock_settings.scraper_concurrency = 5
            mock_settings.scraper_request_timeout_s = 30
            mock_settings.media_download_enabled = False
            mock_settings.scraper_follow_links = False
            mock_settings.scraper_page_body_min_chars = 200
            mock_settings.respect_robots_txt = True

            result = await scrape_topic(ctx, "topic-1")
            assert result == 1


class TestUrlSeenTracking:
    """Change 4: Redis URL dedup should skip seen URLs."""

    @pytest.mark.unit
    @pytest.mark.asyncio
    @patch("anveshak.scraper.jobs.check_robots_allowed", new_callable=AsyncMock, return_value=True)
    @patch("anveshak.scraper.jobs.fetch_html", new_callable=AsyncMock)
    @patch("anveshak.scraper.jobs.extract_article_links")
    @patch("anveshak.scraper.jobs.fetch_article", new_callable=AsyncMock)
    async def test_seen_url_skipped(
        self,
        mock_fetch_article,
        mock_extract,
        mock_fetch_html,
        mock_robots,
    ):
        """URL already in Redis → not fetched again."""

        mock_fetch_html.return_value = "<html><a href='/art1'>A</a></html>"
        mock_extract.return_value = ["https://example.com/art1"]

        source = _make_fake_record(
            {
                "id": "src-1",
                "url_or_handle": "https://example.com",
                "credibility_score": 0.8,
            }
        )

        mock_conn = AsyncMock()
        mock_conn.fetchrow = AsyncMock(side_effect=[{"id": "topic-1", "org_id": "org-1"}])
        mock_conn.fetch = AsyncMock(return_value=[source])

        mock_pool = _make_pool_mock(mock_conn)
        mock_redis = AsyncMock()
        mock_redis.get = AsyncMock(return_value=b"1")  # URL already seen!
        ctx = {"db_pool": mock_pool, "redis": mock_redis}

        with patch("anveshak.scraper.jobs.settings") as mock_settings:
            mock_settings.scraper_concurrency = 5
            mock_settings.scraper_request_timeout_s = 30
            mock_settings.scraper_default_delay_s = 0
            mock_settings.media_download_enabled = False
            mock_settings.scraper_follow_links = True
            mock_settings.scraper_page_body_min_chars = 200
            mock_settings.respect_robots_txt = True
            mock_settings.scraper_url_seen_enabled = True
            mock_settings.scraper_url_seen_ttl_s = 86400
            mock_settings.scraper_per_domain_delay_s = 0
            mock_settings.scraper_per_domain_jitter_s = 0

            result = await scrape_topic(ctx, "topic-1")

        # URL was seen → fetch_article never called
        mock_fetch_article.assert_not_called()
        assert result == 0

    @pytest.mark.unit
    @pytest.mark.asyncio
    @patch("anveshak.scraper.jobs.check_robots_allowed", new_callable=AsyncMock, return_value=True)
    @patch("anveshak.scraper.jobs.fetch_html", new_callable=AsyncMock)
    @patch("anveshak.scraper.jobs.extract_article_links")
    @patch("anveshak.scraper.jobs.fetch_article", new_callable=AsyncMock)
    async def test_new_url_marked_seen_after_fetch(
        self,
        mock_fetch_article,
        mock_extract,
        mock_fetch_html,
        mock_robots,
    ):
        """New URL → fetched, then marked in Redis with TTL."""

        mock_fetch_html.return_value = "<html><a href='/new'>A</a></html>"
        mock_extract.return_value = ["https://example.com/new"]
        mock_fetch_article.return_value = FetchedArticle(
            text="Fresh article about military exercises in the region. " + _ARTICLE_TAIL, html=None
        )

        source = _make_fake_record(
            {
                "id": "src-1",
                "url_or_handle": "https://example.com",
                "credibility_score": 0.8,
            }
        )

        mock_conn = AsyncMock()
        call_count = {"n": 0}

        async def _fetchrow_side_effect(*args, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                return {"id": "topic-1", "org_id": "org-1"}
            return {"id": "content-item-1"}

        mock_conn.fetchrow = AsyncMock(side_effect=_fetchrow_side_effect)
        mock_conn.fetch = AsyncMock(return_value=[source])

        mock_pool = _make_pool_mock(mock_conn)
        mock_redis = AsyncMock()
        mock_redis.get = AsyncMock(return_value=None)  # URL not seen
        mock_redis.set = AsyncMock()
        ctx = {"db_pool": mock_pool, "redis": mock_redis}

        with patch("anveshak.scraper.jobs.settings") as mock_settings:
            mock_settings.scraper_concurrency = 5
            mock_settings.scraper_request_timeout_s = 30
            mock_settings.scraper_default_delay_s = 0
            mock_settings.media_download_enabled = False
            mock_settings.scraper_follow_links = True
            mock_settings.scraper_page_body_min_chars = 200
            mock_settings.respect_robots_txt = True
            mock_settings.scraper_url_seen_enabled = True
            mock_settings.scraper_url_seen_ttl_s = 86400
            mock_settings.scraper_per_domain_delay_s = 0
            mock_settings.scraper_per_domain_jitter_s = 0

            result = await scrape_topic(ctx, "topic-1")

        assert result == 1
        # redis.set was called to mark URL as seen
        mock_redis.set.assert_called_once()
        set_call = mock_redis.set.call_args
        assert (
            set_call[1].get("ex") == 86400 or set_call[0][2]
            if len(set_call[0]) > 2
            else set_call[1].get("ex") == 86400
        )


class TestRateDelay:
    """Tests for per-source rate delay enforcement."""

    @pytest.mark.unit
    @pytest.mark.asyncio
    @patch("anveshak.scraper.jobs.check_robots_allowed", new_callable=AsyncMock, return_value=True)
    @patch("anveshak.scraper.jobs.fetch_article", new_callable=AsyncMock)
    async def test_delay_called_after_fetch(self, mock_fetch_url, mock_robots):
        """asyncio.sleep called with scraper_default_delay_s after successful fetch."""

        mock_fetch_url.return_value = FetchedArticle(
            text="Article content sufficient for testing delay. " + _ARTICLE_TAIL, html=None
        )

        source = _make_fake_record(
            {
                "id": "src-1",
                "url_or_handle": "https://example.com/article",
                "credibility_score": 0.8,
            }
        )

        mock_conn = AsyncMock()
        call_count = {"n": 0}

        async def _fetchrow_side_effect(*args, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                return {"id": "topic-1", "org_id": "org-1"}
            return {"id": "content-item-1"}

        mock_conn.fetchrow = AsyncMock(side_effect=_fetchrow_side_effect)
        mock_conn.fetch = AsyncMock(return_value=[source])

        mock_pool = _make_pool_mock(mock_conn)
        ctx = {"db_pool": mock_pool, "redis": AsyncMock()}

        with (
            patch("anveshak.scraper.jobs.asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
            patch("anveshak.scraper.jobs.settings") as mock_settings,
        ):
            mock_settings.scraper_default_delay_s = 2.0
            mock_settings.scraper_concurrency = 5
            mock_settings.scraper_request_timeout_s = 30
            mock_settings.media_download_enabled = False
            mock_settings.scraper_follow_links = False
            mock_settings.scraper_page_body_min_chars = 200
            mock_settings.respect_robots_txt = True

            result = await scrape_topic(ctx, "topic-1")

            mock_sleep.assert_awaited_once_with(2.0)
            assert result == 1


# ---------------------------------------------------------------------------
# Title: the page's declared headline, not the first line of the body
# ---------------------------------------------------------------------------

# Position of the title among SQL_INSERT_CONTENT's arguments, the SQL included.
_INSERT_TITLE_ARG = 18


async def _scrape_direct_article(article: FetchedArticle) -> list:
    """Run scrape_topic in direct-article mode and return every fetchrow call."""
    source = _make_fake_record(
        {"id": "src-1", "url_or_handle": "https://example.com/story", "credibility_score": 0.8}
    )
    mock_conn = AsyncMock()
    mock_conn.fetchrow = AsyncMock(
        side_effect=[{"id": "topic-1", "org_id": "org-1"}, {"id": "content-item-1"}]
    )
    mock_conn.fetch = AsyncMock(return_value=[source])
    ctx = {"db_pool": _make_pool_mock(mock_conn), "redis": AsyncMock()}

    with (
        patch(
            "anveshak.scraper.jobs.check_robots_allowed",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch(
            "anveshak.scraper.jobs.fetch_article",
            new_callable=AsyncMock,
            return_value=article,
        ),
        patch("anveshak.scraper.jobs.settings") as mock_settings,
    ):
        mock_settings.scraper_concurrency = 5
        mock_settings.scraper_request_timeout_s = 30
        mock_settings.scraper_default_delay_s = 0
        mock_settings.media_download_enabled = False
        mock_settings.scraper_follow_links = False
        mock_settings.scraper_page_body_min_chars = 200
        await scrape_topic(ctx, "topic-1")
    return mock_conn.fetchrow.call_args_list


class TestTitleFromPage:
    BODY = (
        "_Sections_\nPolice probe into the Kaziranga collision found a removed limiter.\n"
        + _ARTICLE_TAIL
    )

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_page_title_is_stored(self):
        calls = await _scrape_direct_article(
            FetchedArticle(text=self.BODY, html=None, title="Kaziranga crash: limiter removed")
        )
        assert calls[1].args[_INSERT_TITLE_ARG] == "Kaziranga crash: limiter removed"

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_body_guess_skips_menu_label_when_page_has_no_title(self):
        calls = await _scrape_direct_article(FetchedArticle(text=self.BODY, html=None))
        assert calls[1].args[_INSERT_TITLE_ARG] == (
            "Police probe into the Kaziranga collision found a removed limiter."
        )


class TestBodyExtensionLabel:
    BODY = "Police probe into the Kaziranga collision found a removed limiter.\n" + _ARTICLE_TAIL

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_web_page_completed_from_jsonld_is_labelled(self):
        calls = await _scrape_direct_article(
            FetchedArticle(text=self.BODY, html=None, body_extension="jsonld_free")
        )
        labels = calls[1].args[13]
        assert labels["body_extension"] == "jsonld_free"
        assert labels["classification"] == "OPEN"

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_web_page_as_rendered_has_no_extension_label(self):
        calls = await _scrape_direct_article(FetchedArticle(text=self.BODY, html=None))
        assert "body_extension" not in calls[1].args[13]


class TestRobotsPerLink:
    @pytest.mark.unit
    @pytest.mark.asyncio
    @patch("anveshak.scraper.jobs.fetch_html", new_callable=AsyncMock)
    @patch("anveshak.scraper.jobs.extract_article_links")
    @patch("anveshak.scraper.jobs.fetch_article", new_callable=AsyncMock)
    async def test_a_link_robots_txt_disallows_is_never_fetched(
        self, mock_fetch_article, mock_extract, mock_fetch_html
    ):
        """robots.txt is judged per URL: an allowed section page can link a disallowed path."""
        mock_fetch_html.return_value = "<html></html>"
        mock_extract.return_value = ["https://example.com/private/a", "https://example.com/news/b"]
        mock_fetch_article.return_value = FetchedArticle(
            text="Article about the convoy. " + _ARTICLE_TAIL, html=None
        )

        async def robots(url: str) -> bool:
            return "/private/" not in url

        source = _make_fake_record(
            {"id": "src-1", "url_or_handle": "https://example.com", "credibility_score": 0.8}
        )
        mock_conn = AsyncMock()
        mock_conn.fetchrow = AsyncMock(
            side_effect=[{"id": "topic-1", "org_id": "org-1"}, {"id": "content-item-1"}]
        )
        mock_conn.fetch = AsyncMock(return_value=[source])
        redis = AsyncMock()
        redis.get = AsyncMock(return_value=None)
        ctx = {"db_pool": _make_pool_mock(mock_conn), "redis": redis}

        with (
            patch("anveshak.scraper.jobs.check_robots_allowed", new=robots),
            patch("anveshak.scraper.jobs.settings.scraper_follow_links", True),
            patch("anveshak.scraper.jobs.settings.media_download_enabled", False),
            patch("anveshak.scraper.jobs.settings.scraper_per_domain_delay_s", 0),
            patch("anveshak.scraper.jobs.settings.scraper_per_domain_jitter_s", 0),
        ):
            await scrape_topic(ctx, "topic-1")

        assert [c.args[0] for c in mock_fetch_article.await_args_list] == [
            "https://example.com/news/b"
        ]


class TestPdfArticleStored:
    """A PDF read by fetch_article is stored like a page, labelled as a PDF."""

    @staticmethod
    def _ctx(source_url: str):
        source = _make_fake_record(
            {"id": "src-1", "url_or_handle": source_url, "credibility_score": 0.8}
        )
        conn = AsyncMock()
        conn.fetchrow = AsyncMock(
            side_effect=[{"id": "topic-1", "org_id": "org-1"}, {"id": "content-item-1"}]
        )
        conn.fetch = AsyncMock(return_value=[source])
        redis = AsyncMock()
        redis.get = AsyncMock(return_value=None)
        return {"db_pool": _make_pool_mock(conn), "redis": redis}, conn

    @staticmethod
    def _labels(conn: AsyncMock) -> dict:
        insert = conn.fetchrow.call_args_list[1]
        return next(a for a in insert.args if isinstance(a, dict) and "classification" in a)

    _PDF = FetchedArticle(
        text="Circular on payment fraud reporting by regulated entities. " + _ARTICLE_TAIL,
        html=None,
        title="RBI Circular 42",
        body_format="pdf",
    )

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_a_followed_pdf_link_is_stored_with_its_format_and_no_media_scan(self):
        ctx, conn = self._ctx("https://example.com/press")
        media = AsyncMock()

        with (
            patch("anveshak.scraper.jobs.settings.scraper_follow_links", True),
            patch("anveshak.scraper.jobs.settings.media_download_enabled", True),
            patch("anveshak.scraper.jobs.settings.scraper_url_seen_enabled", False),
            patch("anveshak.scraper.jobs.settings.scraper_per_domain_delay_s", 0),
            patch("anveshak.scraper.jobs.settings.scraper_per_domain_jitter_s", 0),
            patch(
                "anveshak.scraper.jobs.check_robots_allowed",
                new_callable=AsyncMock,
                return_value=True,
            ),
            patch(
                "anveshak.scraper.jobs.fetch_html",
                new_callable=AsyncMock,
                return_value='<a href="/docs/circular-42.pdf">Circular</a>',
            ),
            patch(
                "anveshak.scraper.jobs.fetch_article",
                new_callable=AsyncMock,
                return_value=self._PDF,
            ) as fetch,
            patch("anveshak.scraper.jobs._download_page_media", new=media),
            patch("anveshak.scraper.jobs.enqueue_analyse_content", new_callable=AsyncMock),
        ):
            inserted = await scrape_topic(ctx, "topic-1")

        assert inserted == 1
        assert fetch.call_args.args[0] == "https://example.com/docs/circular-42.pdf"
        assert self._labels(conn)["body_format"] == "pdf"
        media.assert_not_called()

    @pytest.mark.unit
    @pytest.mark.asyncio
    @pytest.mark.usefixtures("scrape_direct_article_mode")
    async def test_a_pdf_source_is_stored_with_its_format_and_no_media_scan(self):
        ctx, conn = self._ctx("https://example.com/docs/circular-42.pdf")
        media = AsyncMock()

        with (
            patch("anveshak.scraper.jobs.settings.media_download_enabled", True),
            patch(
                "anveshak.scraper.jobs.fetch_article",
                new_callable=AsyncMock,
                return_value=self._PDF,
            ),
            patch("anveshak.scraper.jobs._download_page_media", new=media),
            patch("anveshak.scraper.jobs.enqueue_analyse_content", new_callable=AsyncMock),
        ):
            inserted = await scrape_topic(ctx, "topic-1")

        assert inserted == 1
        assert self._labels(conn)["body_format"] == "pdf"
        media.assert_not_called()

    @pytest.mark.unit
    @pytest.mark.asyncio
    @pytest.mark.usefixtures("scrape_direct_article_mode")
    async def test_a_web_page_carries_no_format_label(self):
        ctx, conn = self._ctx("https://example.com/news/story")
        page = dataclasses.replace(self._PDF, html="<html></html>", body_format=None)

        with (
            patch("anveshak.scraper.jobs.fetch_article", new_callable=AsyncMock, return_value=page),
            patch("anveshak.scraper.jobs.enqueue_analyse_content", new_callable=AsyncMock),
        ):
            await scrape_topic(ctx, "topic-1")

        assert "body_format" not in self._labels(conn)
