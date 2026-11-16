"""Day, week and month boundaries are UTC whatever the session time zone - issue #84.

DATE_TRUNC, TO_CHAR and a ::date cast over a timestamptz all work in the
Postgres session time zone. The frontend builds its axis from UTC midnights
and labels each bucket from the first ten characters of the ISO string, so a
session in Asia/Kolkata would label every bar one day early and put the day
boundary at 05:30 IST. Nothing fails; the chart is silently off by a day.

Each test here runs a query inside a transaction set to Asia/Kolkata, with an
item published at 20:00 UTC. That instant is 01:30 IST on the next day, so a
query truncating in the session time zone puts it in the wrong bucket.

pytest.mark.integration - requires running PostgreSQL.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, time, timedelta

import asyncpg
import pytest

from tests.conftest import LABELS_JSON, TEST_ORG_ID

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

SESSION_TIME_ZONE = "Asia/Kolkata"
HANDLE = "utcboundaryaccount"
PLACE = "utc boundary town"


def _evening_utc(day: datetime) -> datetime:
    """20:00 UTC on the given day, which is 01:30 IST on the next."""
    return datetime.combine(day.date(), time(20, 0), tzinfo=UTC)


def _utc_midnight(day: datetime) -> datetime:
    return datetime.combine(day.date(), time(0, 0), tzinfo=UTC)


def _recent_sunday() -> datetime:
    """The latest Sunday at least two days back, so it sits inside every window."""
    day = datetime.now(UTC) - timedelta(days=2)
    return day - timedelta(days=(day.weekday() - 6) % 7)


@asynccontextmanager
async def _session_in(db_pool: asyncpg.Pool, time_zone: str) -> AsyncIterator[asyncpg.Connection]:
    """A connection whose session time zone is not UTC, for one transaction.

    SET LOCAL ends with the transaction, so the pooled connection goes back
    in UTC and no other test inherits the time zone.
    """
    async with db_pool.acquire() as conn:
        async with conn.transaction():
            # set_config with is_local true is SET LOCAL, with a bound value.
            await conn.execute("SELECT set_config('TimeZone', $1, true)", time_zone)
            yield conn


async def _insert_item(
    conn: asyncpg.Connection,
    *,
    topic_id: str,
    source_id: str,
    captured_at: datetime,
    published_at: datetime | None,
    labels: str = LABELS_JSON,
    narrative_cluster_id: str | None = None,
) -> str:
    item_id = str(uuid.uuid4())
    await conn.execute(
        """
        INSERT INTO content_items (
            id, topic_id, source_id, org_id, raw_text, clean_text,
            content_hash, captured_at, published_at, narrative_cluster_id, labels, content_quality, quality_gate, quality_ruleset
        )
        VALUES ($1, $2, $3, $4, $5, $5, $6, $7, $8, $9, $10::jsonb, 'good', 'passed', 'test:fixture')
        """,
        item_id,
        topic_id,
        source_id,
        TEST_ORG_ID,
        f"utc boundary item {item_id}",
        f"utc-boundary-{item_id}",
        captured_at,
        published_at,
        narrative_cluster_id,
        labels,
    )
    return item_id


class TestTheSessionReallyIsShifted:
    async def test_a_bare_date_trunc_moves_with_the_session(self, db_pool):
        """Guards the other tests: without this they could pass vacuously."""
        instant = _evening_utc(datetime.now(UTC) - timedelta(days=3))

        async with _session_in(db_pool, SESSION_TIME_ZONE) as conn:
            assert await conn.fetchval("SHOW TIME ZONE") == SESSION_TIME_ZONE
            bare = await conn.fetchval("SELECT DATE_TRUNC('day', $1::timestamptz)", instant)

        assert bare != _utc_midnight(instant)


class TestSentimentTimeline:
    @pytest.fixture
    async def topic(self, db_pool, make_topic, make_source) -> str:
        topic_id = await make_topic(name="Integration Test Topic utc timeline")
        source_id = await make_source(name="Test Source utc timeline", platform="rss")
        async with db_pool.acquire() as conn:
            for day in (datetime.now(UTC) - timedelta(days=3), _recent_sunday()):
                await _insert_item(
                    conn,
                    topic_id=topic_id,
                    source_id=source_id,
                    captured_at=datetime.now(UTC),
                    published_at=_evening_utc(day),
                )
        return topic_id

    async def test_day_buckets_are_utc_midnight(self, db_pool, topic):
        from anveshak.api.db.timeline import get_timeline

        async with _session_in(db_pool, SESSION_TIME_ZONE) as conn:
            result = await get_timeline(conn, topic, org_id=TEST_ORG_ID, days=30)

        assert result["bucket"] == "day"
        expected = {
            _utc_midnight(datetime.now(UTC) - timedelta(days=3)),
            _utc_midnight(_recent_sunday()),
        }
        assert {b["bucket"] for b in result["buckets"]} == expected

    async def test_week_buckets_are_monday_utc_midnight(self, db_pool, topic):
        from anveshak.api.db.timeline import get_timeline

        async with _session_in(db_pool, SESSION_TIME_ZONE) as conn:
            result = await get_timeline(conn, topic, org_id=TEST_ORG_ID, days=200)

        assert result["bucket"] == "week"
        # 20:00 UTC on a Sunday is 01:30 IST on the Monday, which a session
        # truncation would move into the following week.
        monday = _utc_midnight(_recent_sunday() - timedelta(days=6))
        buckets = {b["bucket"] for b in result["buckets"]}
        assert monday in buckets
        for bucket in buckets:
            assert bucket.weekday() == 0
            assert bucket.utcoffset() == timedelta(0)
            assert (bucket.hour, bucket.minute) == (0, 0)


class TestActorActivity:
    async def test_activity_days_are_utc_midnight(self, db_pool, make_topic, make_source):
        from anveshak.api.db.actors import get_actor_activity

        topic_id = await make_topic(name="Integration Test Topic utc actor")
        source_id = await make_source(name="Test Source utc actor", platform="twitter")
        day = datetime.now(UTC) - timedelta(days=3)
        labels = json.dumps({**json.loads(LABELS_JSON), "author_handle": f"@{HANDLE}"})
        async with db_pool.acquire() as conn:
            # One dated item, and one whose activity falls back to capture time.
            await _insert_item(
                conn,
                topic_id=topic_id,
                source_id=source_id,
                captured_at=datetime.now(UTC),
                published_at=_evening_utc(day),
                labels=labels,
            )
            await _insert_item(
                conn,
                topic_id=topic_id,
                source_id=source_id,
                captured_at=_evening_utc(day),
                published_at=None,
                labels=labels,
            )

        async with _session_in(db_pool, SESSION_TIME_ZONE) as conn:
            activity = await get_actor_activity(conn, topic_id, HANDLE, org_id=TEST_ORG_ID)

        assert [(a["day"], a["post_count"]) for a in activity] == [(_utc_midnight(day), 2)]


class TestLocationTimeline:
    @pytest.fixture
    async def place(self, db_pool):
        async with db_pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO geocoded_locations (
                    entity_text_normalized, entity_type, latitude, longitude,
                    geocode_confidence, geocode_source, labels
                )
                VALUES ($1, 'GPE', 20.0, 78.0, 0.9, 'geonamescache', $2::jsonb)
                """,
                PLACE,
                LABELS_JSON,
            )
        yield PLACE
        async with db_pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM geocoded_locations WHERE entity_text_normalized = $1", PLACE
            )

    async def test_weeks_start_on_the_utc_monday(self, db_pool, make_topic, make_source, place):
        from anveshak.api.routes.intelligence import SQL_LOCATION_TIMELINE

        topic_id = await make_topic(name="Integration Test Topic utc location")
        source_id = await make_source(name="Test Source utc location", platform="rss")
        sunday = _recent_sunday()
        async with db_pool.acquire() as conn:
            item_id = await _insert_item(
                conn,
                topic_id=topic_id,
                source_id=source_id,
                captured_at=_evening_utc(sunday),
                published_at=None,
            )
            await conn.execute(
                """
                INSERT INTO extracted_entities (
                    id, content_item_id, entity_type, entity_text,
                    confidence, created_at, labels
                )
                VALUES ($1, $2, 'GPE', $3, 1.0, NOW(), $4::jsonb)
                """,
                str(uuid.uuid4()),
                item_id,
                place,
                LABELS_JSON,
            )

        async with _session_in(db_pool, SESSION_TIME_ZONE) as conn:
            rows = await conn.fetch(SQL_LOCATION_TIMELINE, topic_id)

        assert [(r["name"], r["week"]) for r in rows] == [
            (place, (sunday - timedelta(days=6)).date())
        ]


class TestContentArchiveMonth:
    async def test_the_archive_month_is_the_utc_month(self, db_pool, make_topic, make_source):
        from anveshak.analyst.scheduler import SQL_EXPIRED_CONTENT_ITEMS

        topic_id = await make_topic(name="Integration Test Topic utc archive")
        source_id = await make_source(name="Test Source utc archive", platform="rss")
        cluster_id = str(uuid.uuid4())
        # 20:00 UTC on 31 January is 1 February in IST. Old enough to sort
        # first among expired items, so the query's LIMIT cannot hide it.
        captured_at = datetime(2000, 1, 31, 20, 0, tzinfo=UTC)
        async with db_pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO narrative_clusters (
                    id, topic_id, label, item_count, independent_source_count,
                    created_at, updated_at, labels
                )
                VALUES ($1, $2, 'utc archive cluster', 1, 1, NOW(), NOW(), $3::jsonb)
                """,
                cluster_id,
                topic_id,
                LABELS_JSON,
            )
            item_id = await _insert_item(
                conn,
                topic_id=topic_id,
                source_id=source_id,
                captured_at=captured_at,
                published_at=None,
                narrative_cluster_id=cluster_id,
            )

        async with _session_in(db_pool, SESSION_TIME_ZONE) as conn:
            rows = await conn.fetch(SQL_EXPIRED_CONTENT_ITEMS, 1)

        months = {r["month"] for r in rows if r["id"] == item_id}
        assert months == {"2000-01"}
