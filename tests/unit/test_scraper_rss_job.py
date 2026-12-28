"""Unit tests for poll_rss_sources ARQ job.

Bugs caught:
  1. Missing topic → must return 0 immediately (not crash)
  2. No RSS sources for topic → must return 0 (not crash on empty gather)
  3. ON CONFLICT dedup: second identical item returns None from fetchrow → counter stays at 1
  4. Exception on one item must not block remaining items (per-item try/except)
  5. A job cut short (ARQ timeout) must keep every item read before the cut

pytest.mark.unit — no DB, no Redis, no network.
"""

import asyncio
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("scraper_health_writes")]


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
    """Build an item as iter_rss_items yields it.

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


def _yields(items: list) -> Callable[..., AsyncIterator]:
    """Stand in for iter_rss_items: each call streams items, one at a time."""

    async def _stream(
        feed_url: str, *, limiter: object = None, stored_lookup: object = None
    ) -> AsyncIterator:
        for item in items:
            yield item

    return _stream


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
    @patch("anveshak.scraper.jobs.iter_rss_items")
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
    @patch("anveshak.scraper.jobs.iter_rss_items")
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
    @patch("anveshak.scraper.jobs.iter_rss_items")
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
        mock_fetch_rss.side_effect = _yields(
            [
                _rss_item("duplicate text", "https://a.com/1"),
                _rss_item("duplicate text", "https://a.com/2"),
            ]
        )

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
    @patch("anveshak.scraper.jobs.iter_rss_items")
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

        mock_fetch_rss.side_effect = _yields(
            [
                _rss_item("good text one", "https://a.com/1"),
                _rss_item("bad text", "https://a.com/2"),
                _rss_item("good text three", "https://a.com/3"),
            ]
        )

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


def _job_ctx(inner_conn: AsyncMock) -> dict:
    """Build a job ctx whose first acquire serves the topic and its one feed.

    Every later acquire, one per item insert, gets inner_conn.
    """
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


# Position of the url in a SQL_INSERT_CONTENT call's args: the SQL is args[0],
# so $8 sits at index 8.
_INSERT_URL_ARG = 8


class TestSummaryFallbackSkip:
    @staticmethod
    def _fallback_item(url: str):
        from dataclasses import replace

        return replace(_rss_item("Short summary.", url), body_is_feed_fallback=True)

    @pytest.mark.asyncio
    @patch("anveshak.scraper.jobs.enqueue_analyse_content", new_callable=AsyncMock)
    @patch("anveshak.scraper.jobs.iter_rss_items")
    async def test_fallback_skipped_when_url_already_stored(self, mock_fetch_rss, _enqueue):
        from anveshak.scraper.jobs import SQL_URL_ALREADY_STORED, poll_rss_sources

        mock_fetch_rss.side_effect = _yields([self._fallback_item("https://a.com/1")])
        inner_conn = AsyncMock()
        inner_conn.fetchval.return_value = True

        with patch("anveshak.scraper.jobs.log") as log:
            result = await poll_rss_sources(_job_ctx(inner_conn), "topic-1")

        assert result == 0
        inner_conn.fetchval.assert_awaited_once_with(
            SQL_URL_ALREADY_STORED, "topic-1", "https://a.com/1"
        )
        inner_conn.fetchrow.assert_not_called()
        events = [c.args[0] for c in log.info.call_args_list]
        assert "scraper.summary_fallback_skipped" in events

    @pytest.mark.asyncio
    @patch("anveshak.scraper.jobs.enqueue_analyse_content", new_callable=AsyncMock)
    @patch("anveshak.scraper.jobs.iter_rss_items")
    async def test_fallback_stored_when_url_is_new(self, mock_fetch_rss, _enqueue):
        from anveshak.scraper.jobs import poll_rss_sources

        mock_fetch_rss.side_effect = _yields([self._fallback_item("https://a.com/1")])
        inner_conn = AsyncMock()
        inner_conn.fetchval.return_value = False
        inner_conn.fetchrow.return_value = {"id": "new-id"}

        assert await poll_rss_sources(_job_ctx(inner_conn), "topic-1") == 1

    @pytest.mark.asyncio
    @patch("anveshak.scraper.jobs.enqueue_analyse_content", new_callable=AsyncMock)
    @patch("anveshak.scraper.jobs.iter_rss_items")
    async def test_full_text_item_never_checks_the_url(self, mock_fetch_rss, _enqueue):
        from anveshak.scraper.jobs import poll_rss_sources

        mock_fetch_rss.side_effect = _yields([_rss_item("A full article body.", "https://a.com/1")])
        inner_conn = AsyncMock()
        inner_conn.fetchrow.return_value = {"id": "new-id"}

        assert await poll_rss_sources(_job_ctx(inner_conn), "topic-1") == 1
        inner_conn.fetchval.assert_not_called()


# ---------------------------------------------------------------------------
# Each item is stored as it is read, so a job cut short keeps what it read
# ---------------------------------------------------------------------------


class TestItemsStoredAsRead:
    @staticmethod
    def _inserting_conn():
        inner_conn = AsyncMock()
        inner_conn.fetchrow.side_effect = lambda *args: {"id": f"id-{args[_INSERT_URL_ARG]}"}
        return inner_conn

    @staticmethod
    def _inserted_urls(inner_conn) -> list[str]:
        from anveshak.scraper.jobs import SQL_INSERT_CONTENT

        return [
            c.args[_INSERT_URL_ARG]
            for c in inner_conn.fetchrow.call_args_list
            if c.args[0] == SQL_INSERT_CONTENT
        ]

    @pytest.mark.asyncio
    @patch("anveshak.scraper.jobs.enqueue_analyse_content", new_callable=AsyncMock)
    @patch("anveshak.scraper.jobs.iter_rss_items")
    async def test_cancelled_job_keeps_items_already_read(self, mock_iter, _enqueue):
        """Cancelled while resolving item 3, the job has already stored items 1 and 2.

        This is what an ARQ timeout does to a job: it cancels it wherever it is,
        typically inside a browser fetch for the next entry.
        """
        from anveshak.scraper.jobs import poll_rss_sources

        reached_third = asyncio.Event()

        async def _stream(
            feed_url: str, *, limiter: object = None, stored_lookup: object = None
        ) -> AsyncIterator:
            yield _rss_item("first article body", "https://a.com/1")
            yield _rss_item("second article body", "https://a.com/2")
            reached_third.set()
            await asyncio.Event().wait()  # the third entry's fetch never returns
            yield _rss_item("third article body", "https://a.com/3")

        mock_iter.side_effect = _stream
        inner_conn = self._inserting_conn()

        with patch("anveshak.scraper.jobs.log") as log:
            job = asyncio.create_task(poll_rss_sources(_job_ctx(inner_conn), "topic-1"))
            await asyncio.wait_for(reached_third.wait(), timeout=5)
            job.cancel()
            with pytest.raises(asyncio.CancelledError):
                await job

        assert self._inserted_urls(inner_conn) == ["https://a.com/1", "https://a.com/2"]
        cancelled = [c for c in log.warning.call_args_list if c.args[0] == "rss.job_cancelled"]
        assert len(cancelled) == 1
        assert cancelled[0].kwargs["inserted"] == 2

    @pytest.mark.asyncio
    @patch("anveshak.scraper.jobs.enqueue_analyse_content", new_callable=AsyncMock)
    @patch("anveshak.scraper.jobs.iter_rss_items")
    async def test_item_is_stored_before_the_next_is_read(self, mock_iter, _enqueue):
        """The insert for item 1 happens before the stream is asked for item 2."""
        from anveshak.scraper.jobs import poll_rss_sources

        inner_conn = self._inserting_conn()
        stored_when_asked: list[list[str]] = []

        async def _stream(
            feed_url: str, *, limiter: object = None, stored_lookup: object = None
        ) -> AsyncIterator:
            for n in (1, 2):
                stored_when_asked.append(self._inserted_urls(inner_conn))
                yield _rss_item(f"article body {n}", f"https://a.com/{n}")

        mock_iter.side_effect = _stream

        assert await poll_rss_sources(_job_ctx(inner_conn), "topic-1") == 2
        assert stored_when_asked == [[], ["https://a.com/1"]]

    @pytest.mark.asyncio
    @patch("anveshak.scraper.jobs.scraper_fetch_errors_total")
    @patch("anveshak.scraper.jobs.enqueue_analyse_content", new_callable=AsyncMock)
    @patch("anveshak.scraper.jobs.iter_rss_items")
    async def test_stream_failure_keeps_items_already_stored(self, mock_iter, _enqueue, _errors):
        """The stream raising after item 2 keeps items 1-2 and logs rss.feed_failed."""
        from anveshak.scraper.jobs import poll_rss_sources

        async def _stream(
            feed_url: str, *, limiter: object = None, stored_lookup: object = None
        ) -> AsyncIterator:
            yield _rss_item("first article body", "https://a.com/1")
            yield _rss_item("second article body", "https://a.com/2")
            raise RuntimeError("browser crashed")

        mock_iter.side_effect = _stream
        inner_conn = self._inserting_conn()

        with patch("anveshak.scraper.jobs.log") as log:
            result = await poll_rss_sources(_job_ctx(inner_conn), "topic-1")

        assert result == 2
        assert self._inserted_urls(inner_conn) == ["https://a.com/1", "https://a.com/2"]
        failed = [c for c in log.warning.call_args_list if c.args[0] == "rss.feed_failed"]
        assert len(failed) == 1
        assert failed[0].kwargs["feed_url"] == "https://feed.com/rss"

    @pytest.mark.asyncio
    @patch("anveshak.scraper.jobs.enqueue_analyse_content", new_callable=AsyncMock)
    @patch("anveshak.scraper.jobs.iter_rss_items")
    async def test_live_blog_posts_are_each_stored(self, mock_iter, _enqueue):
        """Each post a live page yields is its own row."""
        from anveshak.scraper.jobs import poll_rss_sources

        posts = [
            _rss_item(f"live post body number {n}", f"https://a.com/live#post-{n}")
            for n in range(3)
        ]
        mock_iter.side_effect = _yields(posts)
        inner_conn = self._inserting_conn()

        assert await poll_rss_sources(_job_ctx(inner_conn), "topic-1") == 3
        assert self._inserted_urls(inner_conn) == [p.url for p in posts]

    @pytest.mark.asyncio
    @patch("anveshak.scraper.jobs.enqueue_analyse_content", new_callable=AsyncMock)
    @patch("anveshak.scraper.jobs.iter_rss_items")
    async def test_insert_writes_every_column_from_its_source(self, mock_iter, _enqueue):
        """Pin the whole insert, so a reordered argument fails here.

        Every other test reads only the URL back out of the insert.
        """
        from anveshak.scraper.jobs import SQL_INSERT_CONTENT, poll_rss_sources
        from anveshak.scraper.publication_time import SIGNAL_FEED_PUBLISHED

        published = datetime(2026, 11, 1, 9, 30, tzinfo=UTC)
        item = _rss_item(
            "A full article body about the border.",
            "https://a.com/1",
            title="Border talks",
            published_at=published,
        )
        mock_iter.side_effect = _yields([item])
        inner_conn = self._inserting_conn()

        assert await poll_rss_sources(_job_ctx(inner_conn), "topic-1") == 1

        args = inner_conn.fetchrow.call_args.args
        assert args[0] == SQL_INSERT_CONTENT
        assert len(args) == 21  # the SQL plus $1..$20
        _sql, row_id, topic_id, source_id, raw_text = args[:5]
        assert isinstance(row_id, str) and row_id
        assert (topic_id, source_id, raw_text) == ("topic-1", "s1", item.raw_text)
        assert isinstance(args[5], str) and args[5]  # clean_text
        assert len(args[7]) == 64  # content_hash, SHA-256 hex
        assert args[_INSERT_URL_ARG] == "https://a.com/1"
        assert args[9] == published  # captured_at takes the feed's date
        assert args[10] == 50.0  # credibility_score_at_capture
        assert args[11] == args[12]  # created_at == updated_at
        labels = args[13]
        assert isinstance(labels, dict)
        assert SIGNAL_FEED_PUBLISHED in labels.values()
        assert args[14] is not None and args[15] is not None and args[16] is not None
        assert args[19] == "org-1"
        assert args[20] == published  # published_at

    @pytest.mark.asyncio
    @pytest.mark.parametrize("body_source", ["page", "feed"])
    @patch("anveshak.scraper.jobs.enqueue_analyse_content", new_callable=AsyncMock)
    @patch("anveshak.scraper.jobs.iter_rss_items")
    async def test_labels_record_where_the_body_came_from(self, mock_iter, _enqueue, body_source):
        """The skip in ADR 0013 reads body_source to tell a stored teaser from a page."""
        from dataclasses import replace

        from anveshak.scraper.jobs import poll_rss_sources

        item = replace(_rss_item("A body.", "https://a.com/1"), body_source=body_source)
        mock_iter.side_effect = _yields([item])
        inner_conn = self._inserting_conn()

        assert await poll_rss_sources(_job_ctx(inner_conn), "topic-1") == 1

        labels = inner_conn.fetchrow.call_args.args[13]
        assert labels["body_source"] == body_source
        # Rule 2: the fixed labels are still there beside the derived ones.
        assert labels["classification"] == "OPEN"
        assert labels["publication_time_signal"] == "feed_published"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("body_format", "expected"), [("pdf", "pdf"), (None, None)])
    @patch("anveshak.scraper.jobs.enqueue_analyse_content", new_callable=AsyncMock)
    @patch("anveshak.scraper.jobs.iter_rss_items")
    async def test_labels_record_a_body_read_from_a_pdf(
        self, mock_iter, _enqueue, body_format, expected
    ):
        from dataclasses import replace

        from anveshak.scraper.jobs import poll_rss_sources

        item = replace(
            _rss_item("A body.", "https://a.com/1.pdf"),
            body_source="page",
            body_format=body_format,
        )
        mock_iter.side_effect = _yields([item])
        inner_conn = self._inserting_conn()

        assert await poll_rss_sources(_job_ctx(inner_conn), "topic-1") == 1

        labels = inner_conn.fetchrow.call_args.args[13]
        assert labels.get("body_format") == expected
        assert ("body_format" in labels) is (expected is not None)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("extension", "expected"), [("jsonld_free", "jsonld_free"), (None, None)]
    )
    @patch("anveshak.scraper.jobs.enqueue_analyse_content", new_callable=AsyncMock)
    @patch("anveshak.scraper.jobs.iter_rss_items")
    async def test_labels_record_a_body_completed_from_jsonld(
        self, mock_iter, _enqueue, extension, expected
    ):
        """body_source stays "page": the JSON-LD is part of the page."""
        from dataclasses import replace

        from anveshak.scraper.jobs import poll_rss_sources

        item = replace(
            _rss_item("A body.", "https://a.com/1"), body_source="page", body_extension=extension
        )
        mock_iter.side_effect = _yields([item])
        inner_conn = self._inserting_conn()

        assert await poll_rss_sources(_job_ctx(inner_conn), "topic-1") == 1

        labels = inner_conn.fetchrow.call_args.args[13]
        assert labels.get("body_extension") == expected
        assert ("body_extension" in labels) is (expected is not None)
        assert labels["body_source"] == "page"


# ---------------------------------------------------------------------------
# Stored, unchanged entries are skipped: the job hands the stream its lookup
# ---------------------------------------------------------------------------


class TestStoredLookup:
    @staticmethod
    def _capturing_stream(captured: dict, urls: list[str]) -> Callable[..., AsyncIterator]:
        """Stand in for iter_rss_items: run the lookup it is handed, yield nothing."""

        async def _stream(
            feed_url: str, *, limiter: object = None, stored_lookup: Callable | None = None
        ) -> AsyncIterator:
            captured["lookup"] = stored_lookup
            if stored_lookup is not None:
                captured["result"] = await stored_lookup(urls)
            return
            yield  # an async generator that yields nothing

        return _stream

    @pytest.mark.asyncio
    @patch("anveshak.scraper.jobs.iter_rss_items")
    async def test_lookup_runs_the_stored_entries_query_for_the_topic(
        self, mock_iter: MagicMock
    ) -> None:
        from anveshak.scraper.jobs import SQL_STORED_RSS_ENTRIES, poll_rss_sources
        from anveshak.scraper.rss import StoredEntry
        from anveshak.scraper.settings import settings

        stored_at = datetime(2026, 11, 17, 10, 0, tzinfo=UTC)
        urls = ["https://a.com/1", "https://a.com/2"]
        captured: dict = {}
        mock_iter.side_effect = self._capturing_stream(captured, urls)
        inner_conn = AsyncMock()
        inner_conn.fetch.return_value = [
            {"url": "https://a.com/1", "last_stored_at": stored_at, "has_full_body": True}
        ]

        with patch.object(settings, "rss_skip_unchanged_entries", True):
            await poll_rss_sources(_job_ctx(inner_conn), "topic-1")

        # Scoped to the feed being read: another feed's row for the same URL
        # must not stop this feed's entry from being read.
        inner_conn.fetch.assert_awaited_once_with(
            SQL_STORED_RSS_ENTRIES,
            "topic-1",
            "s1",
            urls,
            settings.rss_full_text_min_chars,
            settings.rss_feed_full_text_min_chars,
        )
        assert captured["result"] == {
            "https://a.com/1": StoredEntry(last_stored_at=stored_at, has_full_body=True)
        }

    @pytest.mark.asyncio
    @patch("anveshak.scraper.jobs.iter_rss_items")
    async def test_setting_off_passes_no_lookup_and_says_so(self, mock_iter: MagicMock) -> None:
        from anveshak.scraper.jobs import poll_rss_sources
        from anveshak.scraper.settings import settings

        captured: dict = {}
        mock_iter.side_effect = self._capturing_stream(captured, [])
        inner_conn = AsyncMock()

        with (
            patch.object(settings, "rss_skip_unchanged_entries", False),
            patch("anveshak.scraper.jobs.log") as log,
        ):
            await poll_rss_sources(_job_ctx(inner_conn), "topic-1")

        assert captured["lookup"] is None
        inner_conn.fetch.assert_not_called()
        disabled = [
            c for c in log.info.call_args_list if c.args[0] == "rss.skip_unchanged.disabled"
        ]
        assert len(disabled) == 1
        assert disabled[0].kwargs["reason"]


def test_stored_entries_sql_binds_five_params() -> None:
    """$1 topic, $2 source, $3 URLs, $4 and $5 the two body bars, as the one caller binds."""
    import re

    from anveshak.scraper.jobs import SQL_STORED_RSS_ENTRIES

    assert sorted(set(re.findall(r"\$(\d+)", SQL_STORED_RSS_ENTRIES))) == ["1", "2", "3", "4", "5"]
    assert "topic_id = $1" in SQL_STORED_RSS_ENTRIES
    assert "source_id = $2" in SQL_STORED_RSS_ENTRIES


def test_stored_entries_sql_reads_the_label_the_writer_writes() -> None:
    """The SQL names body_source and its page value as literals.

    Renaming either constant in rss.py without the SQL would make every row
    read as having no provenance, and the skip would quietly change.
    """
    from anveshak.scraper.jobs import SQL_STORED_RSS_ENTRIES
    from anveshak.scraper.rss import BODY_SOURCE_LABEL, BODY_SOURCE_PAGE

    assert f"labels->>'{BODY_SOURCE_LABEL}' IS NOT DISTINCT FROM '{BODY_SOURCE_PAGE}'" in (
        SQL_STORED_RSS_ENTRIES
    )
    assert f"labels->>'{BODY_SOURCE_LABEL}' IS NULL" in SQL_STORED_RSS_ENTRIES


def test_full_body_threshold_is_the_one_body_from_article_uses() -> None:
    """A row counts as a full body exactly when body_from_article would accept it.

    For a row stored before body_source was recorded, has_full_body is computed
    in SQL from rss_full_text_min_chars. If the fetched-body check ever used a
    different bar, a summary-only row could pass as a full body and its article
    would never be fetched.
    """
    from anveshak.scraper.rss import FetchedArticle, body_from_article
    from anveshak.scraper.settings import settings

    at_bar = "x" * settings.rss_full_text_min_chars
    below = "x" * (settings.rss_full_text_min_chars - 1)

    assert body_from_article(FetchedArticle(text=at_bar, html=None), "https://a.com") == at_bar
    assert body_from_article(FetchedArticle(text=below, html=None), "https://a.com") is None
