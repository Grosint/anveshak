"""Unit tests for poll_rss_sources ARQ job.

Bugs caught:
  1. Missing topic → must return 0 immediately (not crash)
  2. No RSS sources for topic → must return 0 (not crash on empty gather)
  3. ON CONFLICT dedup: second identical item returns None from fetchrow → counter stays at 1
  4. Exception on one item must not block remaining items (per-item try/except)

pytest.mark.unit — no DB, no Redis, no network.
"""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytestmark = pytest.mark.unit


def _make_pool_and_conn():
    """Build the canonical pool + conn mock."""
    pool = MagicMock()
    conn = AsyncMock()
    acm = MagicMock()
    acm.__aenter__ = AsyncMock(return_value=conn)
    acm.__aexit__ = AsyncMock(return_value=False)
    pool.acquire.return_value = acm
    return pool, conn


def _rss_item(raw_text: str, url: str, title: str = "Test", published_at=None):
    """Build an item as fetch_rss_items returns it.

    The real dataclass rather than a stand-in, so a field added to it fails
    here instead of being silently absent from what the job is handed.
    """
    from anveshak.scraper.publication_time import SIGNAL_FEED_PUBLISHED
    from anveshak.scraper.rss import RssItem

    return RssItem(
        raw_text=raw_text,
        url=url,
        title=title,
        published_at=published_at or datetime.now(UTC),
        published_at_signal=SIGNAL_FEED_PUBLISHED,
    )


def _source_row(source_id: str, url: str, credibility: float = 50.0):
    return {
        "id": source_id,
        "url_or_handle": url,
        "credibility_score": credibility,
    }


# ---------------------------------------------------------------------------
# poll_rss_sources
# ---------------------------------------------------------------------------


class TestPollRssSources:
    @pytest.mark.asyncio
    @patch("anveshak.scraper.jobs.fetch_rss_items", new_callable=AsyncMock)
    async def test_topic_not_found(self, mock_fetch_rss):
        """conn.fetchrow(SQL_GET_TOPIC) returns None → returns 0."""
        from anveshak.scraper.jobs import poll_rss_sources

        pool, conn = _make_pool_and_conn()
        conn.fetchrow.return_value = None  # topic not found
        ctx = {"db_pool": pool, "redis": MagicMock()}

        result = await poll_rss_sources(ctx, "nonexistent-topic")

        assert result == 0
        mock_fetch_rss.assert_not_called()

    @pytest.mark.asyncio
    @patch("anveshak.scraper.jobs.fetch_rss_items", new_callable=AsyncMock)
    async def test_no_sources(self, mock_fetch_rss):
        """Topic exists, but no RSS sources → returns 0."""
        from anveshak.scraper.jobs import poll_rss_sources

        pool, conn = _make_pool_and_conn()
        conn.fetchrow.return_value = {"id": "topic-1", "org_id": "org-1"}  # topic exists
        conn.fetch.return_value = []  # no RSS sources
        ctx = {"db_pool": pool, "redis": MagicMock()}

        result = await poll_rss_sources(ctx, "topic-1")

        assert result == 0
        mock_fetch_rss.assert_not_called()

    @pytest.mark.asyncio
    @patch("anveshak.scraper.jobs.scraper_items_fetched_total")
    @patch("anveshak.scraper.derive.extract_title", return_value="Title")
    @patch("anveshak.scraper.derive.compute_clean_hash", return_value="cleanhash1")
    @patch("anveshak.scraper.derive.clean_extracted_text", return_value="cleaned text")
    @patch("anveshak.scraper.derive.compute_content_hash")
    @patch("anveshak.scraper.jobs.fetch_rss_items", new_callable=AsyncMock)
    async def test_dedup_via_on_conflict(
        self,
        mock_fetch_rss,
        mock_hash,
        mock_clean,
        mock_clean_hash,
        mock_title,
        mock_metric,
    ):
        """Two items with same content_hash — second insert returns None (ON CONFLICT) → counter=1."""
        from anveshak.scraper.jobs import poll_rss_sources

        # Both items produce the same content_hash
        mock_hash.return_value = "same-hash"
        mock_fetch_rss.return_value = [
            _rss_item("duplicate text", "https://a.com/1"),
            _rss_item("duplicate text", "https://a.com/2"),
        ]

        # First call setup: topic lookup + sources lookup on the outer conn
        outer_pool, outer_conn = _make_pool_and_conn()
        outer_conn.fetchrow.return_value = {"id": "topic-1", "org_id": "org-1"}
        outer_conn.fetch.return_value = [_source_row("s1", "https://feed.com/rss")]

        # Inner conn for per-item inserts: first returns a row (inserted), second returns None (dedup)
        inner_conn = AsyncMock()
        inner_conn.fetchrow.side_effect = [{"id": "new-id"}, None]

        inner_acm = MagicMock()
        inner_acm.__aenter__ = AsyncMock(return_value=inner_conn)
        inner_acm.__aexit__ = AsyncMock(return_value=False)

        # pool.acquire returns outer_conn first (for topic+sources), then inner_conn for each item
        call_count = 0
        outer_acm = MagicMock()
        outer_acm.__aenter__ = AsyncMock(return_value=outer_conn)
        outer_acm.__aexit__ = AsyncMock(return_value=False)

        def acquire_side_effect():
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return outer_acm
            return inner_acm

        outer_pool.acquire.side_effect = acquire_side_effect

        ctx = {"db_pool": outer_pool, "redis": MagicMock()}
        result = await poll_rss_sources(ctx, "topic-1")

        assert result == 1  # only 1 inserted, second was dedup'd

    @pytest.mark.asyncio
    @patch("anveshak.scraper.jobs.scraper_items_fetched_total")
    @patch("anveshak.scraper.jobs.scraper_fetch_errors_total")
    @patch("anveshak.scraper.derive.extract_title", return_value="Title")
    @patch("anveshak.scraper.derive.compute_clean_hash", return_value="cleanhash")
    @patch("anveshak.scraper.derive.clean_extracted_text")
    @patch("anveshak.scraper.derive.compute_content_hash", return_value="hash1")
    @patch("anveshak.scraper.jobs.fetch_rss_items", new_callable=AsyncMock)
    async def test_item_error_continues(
        self,
        mock_fetch_rss,
        mock_hash,
        mock_clean,
        mock_clean_hash,
        mock_title,
        mock_errors_metric,
        mock_items_metric,
    ):
        """Item 2 raises during clean → items 1 and 3 still inserted."""
        from anveshak.scraper.jobs import poll_rss_sources

        mock_fetch_rss.return_value = [
            _rss_item("good text one", "https://a.com/1"),
            _rss_item("bad text", "https://a.com/2"),
            _rss_item("good text three", "https://a.com/3"),
        ]

        # clean_extracted_text raises on the second call
        mock_clean.side_effect = [
            "cleaned one",
            ValueError("Encoding error in content"),
            "cleaned three",
        ]

        # Outer conn for topic + sources
        outer_pool, outer_conn = _make_pool_and_conn()
        outer_conn.fetchrow.return_value = {"id": "topic-1", "org_id": "org-1"}
        outer_conn.fetch.return_value = [_source_row("s1", "https://feed.com/rss")]

        # Inner conn for per-item inserts — returns a row each time (successful insert)
        inner_conn = AsyncMock()
        inner_conn.fetchrow.return_value = {"id": "new-id"}

        inner_acm = MagicMock()
        inner_acm.__aenter__ = AsyncMock(return_value=inner_conn)
        inner_acm.__aexit__ = AsyncMock(return_value=False)

        call_count = 0
        outer_acm = MagicMock()
        outer_acm.__aenter__ = AsyncMock(return_value=outer_conn)
        outer_acm.__aexit__ = AsyncMock(return_value=False)

        def acquire_side_effect():
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return outer_acm
            return inner_acm

        outer_pool.acquire.side_effect = acquire_side_effect

        ctx = {"db_pool": outer_pool, "redis": MagicMock()}
        result = await poll_rss_sources(ctx, "topic-1")

        # Items 1 and 3 inserted, item 2 failed → count = 2
        assert result == 2


# ---------------------------------------------------------------------------
# Summary fallback: not stored beside the full article for the same URL
# ---------------------------------------------------------------------------


class TestSummaryFallbackSkip:
    @staticmethod
    def _ctx(inner_conn):
        outer_pool, outer_conn = _make_pool_and_conn()
        outer_conn.fetchrow.return_value = {"id": "topic-1", "org_id": "org-1"}
        outer_conn.fetch.return_value = [_source_row("s1", "https://feed.com/rss")]
        inner_acm = MagicMock()
        inner_acm.__aenter__ = AsyncMock(return_value=inner_conn)
        inner_acm.__aexit__ = AsyncMock(return_value=False)
        outer_acm = MagicMock()
        outer_acm.__aenter__ = AsyncMock(return_value=outer_conn)
        outer_acm.__aexit__ = AsyncMock(return_value=False)
        acquires = iter([outer_acm])
        outer_pool.acquire.side_effect = lambda: next(acquires, inner_acm)
        return {"db_pool": outer_pool, "redis": AsyncMock()}

    @staticmethod
    def _fallback_item(url: str):
        from dataclasses import replace

        return replace(_rss_item("Short summary.", url), body_is_feed_fallback=True)

    @pytest.mark.asyncio
    @patch("anveshak.scraper.jobs.enqueue_analyse_content", new_callable=AsyncMock)
    @patch("anveshak.scraper.jobs.fetch_rss_items", new_callable=AsyncMock)
    async def test_fallback_skipped_when_url_already_stored(self, mock_fetch_rss, _enqueue):
        from anveshak.scraper.jobs import SQL_URL_ALREADY_STORED, poll_rss_sources

        mock_fetch_rss.return_value = [self._fallback_item("https://a.com/1")]
        inner_conn = AsyncMock()
        inner_conn.fetchval.return_value = True

        with patch("anveshak.scraper.jobs.log") as log:
            result = await poll_rss_sources(self._ctx(inner_conn), "topic-1")

        assert result == 0
        inner_conn.fetchval.assert_awaited_once_with(
            SQL_URL_ALREADY_STORED, "topic-1", "https://a.com/1"
        )
        inner_conn.fetchrow.assert_not_called()
        events = [c.args[0] for c in log.info.call_args_list]
        assert "scraper.summary_fallback_skipped" in events

    @pytest.mark.asyncio
    @patch("anveshak.scraper.jobs.enqueue_analyse_content", new_callable=AsyncMock)
    @patch("anveshak.scraper.jobs.fetch_rss_items", new_callable=AsyncMock)
    async def test_fallback_stored_when_url_is_new(self, mock_fetch_rss, _enqueue):
        from anveshak.scraper.jobs import poll_rss_sources

        mock_fetch_rss.return_value = [self._fallback_item("https://a.com/1")]
        inner_conn = AsyncMock()
        inner_conn.fetchval.return_value = False
        inner_conn.fetchrow.return_value = {"id": "new-id"}

        assert await poll_rss_sources(self._ctx(inner_conn), "topic-1") == 1

    @pytest.mark.asyncio
    @patch("anveshak.scraper.jobs.enqueue_analyse_content", new_callable=AsyncMock)
    @patch("anveshak.scraper.jobs.fetch_rss_items", new_callable=AsyncMock)
    async def test_full_text_item_never_checks_the_url(self, mock_fetch_rss, _enqueue):
        from anveshak.scraper.jobs import poll_rss_sources

        mock_fetch_rss.return_value = [_rss_item("A full article body.", "https://a.com/1")]
        inner_conn = AsyncMock()
        inner_conn.fetchrow.return_value = {"id": "new-id"}

        assert await poll_rss_sources(self._ctx(inner_conn), "topic-1") == 1
        inner_conn.fetchval.assert_not_called()
