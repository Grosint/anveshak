"""SQL_STORED_RSS_ENTRIES against the real schema.

The poll skips the page fetch for an entry this lookup reports stored with a
full body. A wrong aggregate or a missing topic filter would skip entries that
still need reading, or skip on another topic's or another feed's rows. See ADR 0013.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest
from anveshak.scraper.settings import settings

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

# The thresholds the job binds, so the test cannot drift from the settings.
_MIN_CHARS = settings.rss_full_text_min_chars
_FEED_MIN_CHARS = settings.rss_feed_full_text_min_chars
_EARLIER = datetime(2026, 11, 16, 9, 0, tzinfo=UTC)
_LATER = _EARLIER + timedelta(hours=3)


async def _insert(
    db_pool: asyncpg.Pool,
    topic_id: str,
    source_id: str,
    *,
    url: str,
    raw_text: str,
    created_at: datetime,
    quality: str = "good",
    body_source: str | None = None,
) -> str:
    content_id = str(uuid.uuid4())
    labels = {"classification": "OPEN", "domain": "osint", "owner_org": "anveshak"}
    if body_source is not None:
        labels["body_source"] = body_source
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO content_items (
                id, topic_id, source_id, org_id, raw_text, clean_text, url,
                content_hash, captured_at, created_at, labels,
                content_quality, quality_gate, quality_ruleset
            )
            VALUES ($1, $2, $3, $4, $5, $5, $6, $7, $8, $8,
                    $10, $9, 'passed', 'test:fixture')
            """,
            content_id,
            topic_id,
            source_id,
            "org-integration-test",
            raw_text,
            url,
            content_id,
            created_at,
            quality,
            labels,
        )
    return content_id


@pytest.fixture
async def cleanup_content(db_pool):
    created: list[str] = []
    yield created
    if created:
        async with db_pool.acquire() as conn:
            await conn.execute("DELETE FROM content_items WHERE id = ANY($1::text[])", created)


async def test_stored_entries_reports_each_url_once_for_its_topic_and_source(
    db_pool, make_topic, make_source, cleanup_content
):
    from anveshak.scraper.jobs import SQL_STORED_RSS_ENTRIES

    topic_id = await make_topic(name="Integration Test Topic stored rss")
    other_topic = await make_topic(name="Integration Test Topic stored rss other")
    source_id = await make_source(name="Test Source stored rss")
    other_source = await make_source(name="Test Source stored rss other")
    full, summary, both, elsewhere, other_feed, junk, absent = (
        f"https://example.com/{name}-{uuid.uuid4()}"
        for name in ("full", "summary", "both", "elsewhere", "other-feed", "junk", "absent")
    )
    long_body, short_body = "x" * _MIN_CHARS, "x" * (_MIN_CHARS - 1)

    for url, raw_text, created_at, topic, source, quality in [
        (full, long_body, _EARLIER, topic_id, source_id, "good"),
        (summary, short_body, _EARLIER, topic_id, source_id, "good"),
        # A summary stored first, the full article later: MAX and BOOL_OR.
        (both, short_body, _EARLIER, topic_id, source_id, "good"),
        (both, long_body + " edited", _LATER, topic_id, source_id, "good"),
        # Another topic's full article does not count for this topic.
        (elsewhere, long_body, _LATER, other_topic, source_id, "good"),
        # Another feed's row under this URL does not stop this feed reading it.
        (other_feed, long_body + " other", _LATER, topic_id, other_source, "good"),
        # A long page the gate rated low_quality is not a full body.
        (junk, long_body + " junk", _LATER, topic_id, source_id, "low_quality"),
    ]:
        cleanup_content.append(
            await _insert(
                db_pool,
                topic,
                source,
                url=url,
                raw_text=raw_text,
                created_at=created_at,
                quality=quality,
            )
        )

    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            SQL_STORED_RSS_ENTRIES,
            topic_id,
            source_id,
            [full, summary, both, elsewhere, other_feed, junk, absent],
            _MIN_CHARS,
            _FEED_MIN_CHARS,
        )

    got = {row["url"]: (row["last_stored_at"], row["has_full_body"]) for row in rows}
    assert got == {
        full: (_EARLIER, True),
        summary: (_EARLIER, False),
        both: (_LATER, True),
        junk: (_LATER, False),
    }


async def test_full_body_is_decided_by_where_the_body_came_from(
    db_pool, make_topic, make_source, cleanup_content
):
    """A stored teaser is read again; a short page body is not.

    The live bug stored 200 to 258 character feed teasers as articles. Length
    alone cannot tell such a teaser from a short real article fetched from its
    page, so body_source decides, and length decides only for a row stored
    before body_source was recorded.
    """
    from anveshak.scraper.jobs import SQL_STORED_RSS_ENTRIES

    topic_id = await make_topic(name="Integration Test Topic stored rss provenance")
    source_id = await make_source(name="Test Source stored rss provenance")
    names = (
        "teaser",
        "short-page",
        "long-feed",
        "legacy-long",
        "legacy-short",
        "junk-page",
    )
    teaser, short_page, long_feed, legacy_long, legacy_short, junk_page = (
        f"https://example.com/{name}-{uuid.uuid4()}" for name in names
    )

    for url, raw_text, body_source, quality in [
        # The live case: a 250-character teaser kept after the fetch fell back.
        (teaser, "t" * 250, "feed", "good"),
        # A real article that is short, fetched from its page.
        (short_page, "p" * 880, "page", "good"),
        # A feed carrying the whole article.
        (long_feed, "f" * _FEED_MIN_CHARS, "feed", "good"),
        # Stored before body_source was recorded: the old length test holds.
        (legacy_long, "l" * _MIN_CHARS, None, "good"),
        (legacy_short, "s" * (_MIN_CHARS - 1), None, "good"),
        # A page body the gate rated low_quality is still no full body.
        (junk_page, "j" * 880, "page", "low_quality"),
    ]:
        cleanup_content.append(
            await _insert(
                db_pool,
                topic_id,
                source_id,
                url=url,
                raw_text=raw_text,
                created_at=_EARLIER,
                quality=quality,
                body_source=body_source,
            )
        )

    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            SQL_STORED_RSS_ENTRIES,
            topic_id,
            source_id,
            [teaser, short_page, long_feed, legacy_long, legacy_short, junk_page],
            _MIN_CHARS,
            _FEED_MIN_CHARS,
        )

    assert {row["url"]: row["has_full_body"] for row in rows} == {
        teaser: False,
        short_page: True,
        long_feed: True,
        legacy_long: True,
        legacy_short: False,
        junk_page: False,
    }


async def test_topic_url_index_exists(db_pool: asyncpg.Pool) -> None:
    """Migration 006: by topic and a hash of the URL, so a long URL cannot break an insert."""
    async with db_pool.acquire() as conn:
        indexdef = await conn.fetchval(
            "SELECT indexdef FROM pg_indexes WHERE indexname = 'idx_content_items_topic_url'"
        )
    assert indexdef is not None
    assert "(topic_id, md5(url))" in indexdef


async def test_a_url_longer_than_a_btree_entry_still_inserts(
    db_pool, make_topic, make_source, cleanup_content
):
    """A btree entry holds about 2.7 kB; a feed link can be longer."""
    topic_id = await make_topic(name="Integration Test Topic stored rss long url")
    source_id = await make_source(name="Test Source stored rss long url")
    # Random, so compression cannot shrink it under the limit: 12.8 kB.
    url = "https://example.com/" + "".join(uuid.uuid4().hex for _ in range(400))

    content_id = await _insert(
        db_pool, topic_id, source_id, url=url, raw_text="x" * 300, created_at=_EARLIER
    )
    cleanup_content.append(content_id)

    async with db_pool.acquire() as conn:
        stored = await conn.fetchval("SELECT url FROM content_items WHERE id = $1", content_id)
    assert stored == url
