"""X recent search attaches each tweet to its author as a real source.

The bug this pins: XPollingAdapter yielded every tweet with the adapter id as
its source_handle. No sources row has that handle, so ingest_raw_item dropped
every tweet as an unknown source, after the spend guard had already charged
the reads. Enabling X spent budget on every poll and stored nothing.

The fix makes the posting account the source. This test drives the real
poll_social_topic job, with the real ingest path, the real test database and a
real Redis spend guard. Only tweepy's HTTP call is stubbed.

See ADR 0014.
"""

from __future__ import annotations

import random
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import tweepy
from anveshak.social import jobs as social_jobs
from anveshak.social.adapters import x_adapter
from anveshak.social.adapters.x_adapter import XPollingAdapter, XSpendGuard
from anveshak.social.ingest import discovered_source_id
from anveshak.social.settings import settings
from anveshak.source_rubric import creation_score

from tests.conftest import TEST_ORG_ID

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

MAX_RESULTS = 10
USER_READ_UNITS = 2


def _author_url(author_id: str) -> str:
    return f"https://x.com/i/user/{author_id}"


@pytest.fixture
def authors() -> list[dict[str, str]]:
    """Two X accounts with ids unique to this run, so no earlier row collides."""
    base = random.randint(10**15, 10**16)
    return [
        {"id": str(base), "username": "border_watch", "name": "Border Watch"},
        {"id": str(base + 1), "username": "leh_reporter", "name": "leh_reporter"},
    ]


@pytest.fixture
def tweets(authors: list[dict[str, str]]) -> list[dict[str, str]]:
    run = uuid.uuid4().hex[:8]
    return [
        {
            "id": f"9{run_index}{random.randint(10**12, 10**13)}",
            "text": f"IAF jets scrambled near the LoC tonight, run {run} item {run_index}",
            "author_id": author["id"],
            "created_at": "2026-11-20T10:00:00.000Z",
            "lang": "en",
        }
        for run_index, author in enumerate([authors[0], authors[0], authors[1]])
    ]


@pytest.fixture
async def guard_key(redis_conn):
    """A spend-guard key private to this test, so the live monthly counter is untouched."""
    key = f"anveshak:x:monthly_reads:test:{uuid.uuid4().hex}"
    yield key
    await redis_conn.delete(key)


@pytest.fixture
async def discovered_source_cleanup(db_pool, authors):
    """Delete the source rows the poll creates. content_items and org_sources cascade."""
    yield
    handles = [_author_url(a["id"]) for a in authors]
    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM sources WHERE platform = 'twitter' AND url_or_handle = ANY($1::text[])",
            handles,
        )


def _search_response(tweets: list[dict[str, str]], authors: list[dict[str, str]]):
    return tweepy.Response(
        data=[tweepy.Tweet({**t, "edit_history_tweet_ids": [t["id"]]}) for t in tweets],
        includes={"users": [tweepy.User(a) for a in authors]},
        errors=[],
        meta={"result_count": len(tweets)},
    )


async def _poll_once(db_pool, redis_conn, topic_id, guard_key, response):
    adapter = XPollingAdapter(MagicMock())
    client = MagicMock()
    client.search_recent_tweets = AsyncMock(return_value=response)
    adapter._client = client
    adapter._spend_guard = XSpendGuard(redis_conn, settings.x_monthly_read_cap)

    arq_pool = MagicMock()
    arq_pool.enqueue_job = AsyncMock(return_value=MagicMock(job_id="test-job"))
    ctx = {"db_pool": db_pool, "arq_pool": arq_pool, "redis": arq_pool}

    with (
        patch.dict(social_jobs._ADAPTERS, {adapter.adapter_id: adapter}, clear=True),
        patch.dict(social_jobs._CIRCUIT_BREAKERS, {}, clear=True),
        patch.object(x_adapter, "_monthly_key", return_value=guard_key),
        patch.object(settings, "x_max_results", MAX_RESULTS),
        patch.object(settings, "x_user_read_units", USER_READ_UNITS),
    ):
        result = await social_jobs.poll_social_topic(ctx, topic_id, include_x=True)
    return result, client


class TestXSearchAttachesTweetsToAuthors:
    async def test_poll_stores_every_tweet_under_its_author(
        self,
        db_pool,
        redis_conn,
        make_topic,
        authors,
        tweets,
        guard_key,
        discovered_source_cleanup,
    ):
        topic_id = await make_topic(name="X Search Source Topic", keywords=["IAF", "LoC"])

        result, client = await _poll_once(
            db_pool, redis_conn, topic_id, guard_key, _search_response(tweets, authors)
        )

        assert result["inserted_by_platform"]["twitter"] == 3

        # The search asked X for the authors in the same call.
        kwargs = client.search_recent_tweets.await_args.kwargs
        assert "author_id" in kwargs["expansions"]
        assert {"username", "name"} <= set(kwargs["user_fields"])

        async with db_pool.acquire() as conn:
            sources = await conn.fetch(
                "SELECT id, name, url_or_handle, org_id, labels, is_active, credibility_score "
                "FROM sources WHERE platform = 'twitter' AND url_or_handle = ANY($1::text[]) "
                "ORDER BY url_or_handle",
                [_author_url(a["id"]) for a in authors],
            )
            items = await conn.fetch(
                "SELECT source_id, labels FROM content_items WHERE topic_id = $1", topic_id
            )
            links = await conn.fetch(
                "SELECT org_id, source_id FROM org_sources WHERE source_id = ANY($1::text[])",
                [s["id"] for s in sources],
            )
            topic_links = await conn.fetchval(
                "SELECT COUNT(*) FROM topic_sources WHERE topic_id = $1", topic_id
            )

        by_handle = {s["url_or_handle"]: s for s in sources}
        assert set(by_handle) == {_author_url(a["id"]) for a in authors}

        # Display name differs from username: both shown. Same: username only.
        assert by_handle[_author_url(authors[0]["id"])]["name"] == "@border_watch (Border Watch)"
        assert by_handle[_author_url(authors[1]["id"])]["name"] == "@leh_reporter"

        for source in sources:
            assert source["org_id"] == TEST_ORG_ID
            assert source["is_active"] is True
            assert source["credibility_score"] == creation_score(source["url_or_handle"])[0]
            assert source["labels"]["classification"] == "OPEN"
            assert source["labels"]["discovered_by"] == "x-polling-v1"
            assert source["id"] == discovered_source_id("twitter", source["url_or_handle"])

        assert len(items) == 3
        source_ids = [i["source_id"] for i in items]
        assert source_ids.count(by_handle[_author_url(authors[0]["id"])]["id"]) == 2
        assert source_ids.count(by_handle[_author_url(authors[1]["id"])]["id"]) == 1
        assert {i["labels"]["author_handle"] for i in items} == {"border_watch", "leh_reporter"}

        assert {(link["org_id"], link["source_id"]) for link in links} == {
            (TEST_ORG_ID, s["id"]) for s in sources
        }
        # A discovered account is not a topic's chosen source.
        assert topic_links == 0

        # Worst case charged before the call: every tweet by a different author.
        assert int(await redis_conn.get(guard_key)) == MAX_RESULTS * (1 + USER_READ_UNITS)

    async def test_second_poll_reuses_sources_and_follows_a_rename(
        self,
        db_pool,
        redis_conn,
        make_topic,
        authors,
        tweets,
        guard_key,
        discovered_source_cleanup,
    ):
        topic_id = await make_topic(name="X Search Source Topic", keywords=["IAF", "LoC"])
        await _poll_once(
            db_pool, redis_conn, topic_id, guard_key, _search_response(tweets, authors)
        )

        renamed = [{**authors[0], "username": "border_watch_in"}, authors[1]]
        fresh = [{**t, "text": t["text"] + " update", "id": t["id"] + "1"} for t in tweets]
        result, _ = await _poll_once(
            db_pool, redis_conn, topic_id, guard_key, _search_response(fresh, renamed)
        )
        assert result["inserted_by_platform"]["twitter"] == 3

        async with db_pool.acquire() as conn:
            count = await conn.fetchval(
                "SELECT COUNT(*) FROM sources WHERE platform = 'twitter' "
                "AND url_or_handle = ANY($1::text[])",
                [_author_url(a["id"]) for a in authors],
            )
            name = await conn.fetchval(
                "SELECT name FROM sources WHERE platform = 'twitter' AND url_or_handle = $1",
                _author_url(authors[0]["id"]),
            )
        assert count == 2
        assert name == "@border_watch_in (Border Watch)"


OTHER_ORG_ID = "org-integration-test-x-b"


@pytest.fixture
async def other_org(db_pool, ensure_org):
    """A second org, removed after the topics and sources that reference it."""
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO organizations (id, name, slug, created_at, updated_at, labels) "
            "VALUES ($1, 'X Source Test Org B', 'x-source-test-b', NOW(), NOW(), $2) "
            "ON CONFLICT (id) DO NOTHING",
            OTHER_ORG_ID,
            {"classification": "OPEN", "domain": "osint", "owner_org": "anveshak"},
        )
    yield OTHER_ORG_ID
    async with db_pool.acquire() as conn:
        await conn.execute("DELETE FROM org_sources WHERE org_id = $1", OTHER_ORG_ID)
        await conn.execute("DELETE FROM organizations WHERE id = $1", OTHER_ORG_ID)


async def _register_by_hand(db_pool, make_source, author, *, org_id, active=True):
    source_id = await make_source(
        name="Handler, op LEH",
        url_or_handle=_author_url(author["id"]),
        platform="twitter",
        org_id=org_id,
    )
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO org_sources (org_id, source_id) VALUES ($1, $2)", org_id, source_id
        )
        await conn.execute("UPDATE sources SET is_active = $2 WHERE id = $1", source_id, active)
    return source_id


class TestOrgBoundaries:
    async def test_another_orgs_registered_account_is_never_shared(
        self,
        other_org,
        db_pool,
        redis_conn,
        make_topic,
        make_source,
        authors,
        tweets,
        guard_key,
        discovered_source_cleanup,
    ):
        """Org A's name for an account must not reach org B (security audit, ADR 0014)."""
        private_id = await _register_by_hand(db_pool, make_source, authors[0], org_id=TEST_ORG_ID)
        topic_b = await make_topic(name="X Search Source Topic", keywords=["IAF"], org_id=other_org)

        result, _ = await _poll_once(
            db_pool, redis_conn, topic_b, guard_key, _search_response(tweets, authors)
        )
        assert result["inserted_by_platform"]["twitter"] == 3

        async with db_pool.acquire() as conn:
            used = await conn.fetch(
                "SELECT DISTINCT source_id FROM content_items WHERE topic_id = $1", topic_b
            )
            private_links = await conn.fetch(
                "SELECT org_id FROM org_sources WHERE source_id = $1", private_id
            )
            discovered = await conn.fetchrow(
                "SELECT id, name FROM sources WHERE id = $1",
                discovered_source_id("twitter", _author_url(authors[0]["id"])),
            )
        assert private_id not in {r["source_id"] for r in used}
        assert [r["org_id"] for r in private_links] == [TEST_ORG_ID]
        assert discovered is not None
        assert discovered["name"] == "@border_watch (Border Watch)"

    async def test_own_orgs_registered_account_is_used_as_it_is(
        self,
        db_pool,
        redis_conn,
        make_topic,
        make_source,
        authors,
        tweets,
        guard_key,
        discovered_source_cleanup,
    ):
        own_id = await _register_by_hand(db_pool, make_source, authors[0], org_id=TEST_ORG_ID)
        topic_id = await make_topic(name="X Search Source Topic", keywords=["IAF"])
        await _poll_once(
            db_pool, redis_conn, topic_id, guard_key, _search_response(tweets, authors)
        )

        async with db_pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT ci.source_id, s.name FROM content_items ci "
                "JOIN sources s ON s.id = ci.source_id "
                "WHERE ci.topic_id = $1 AND s.url_or_handle = $2",
                topic_id,
                _author_url(authors[0]["id"]),
            )
        assert {(r["source_id"], r["name"]) for r in rows} == {(own_id, "Handler, op LEH")}

    async def test_switched_off_account_is_not_registered_again(
        self,
        db_pool,
        redis_conn,
        make_topic,
        make_source,
        authors,
        tweets,
        guard_key,
        discovered_source_cleanup,
    ):
        await _register_by_hand(db_pool, make_source, authors[0], org_id=TEST_ORG_ID, active=False)
        topic_id = await make_topic(name="X Search Source Topic", keywords=["IAF"])
        result, _ = await _poll_once(
            db_pool, redis_conn, topic_id, guard_key, _search_response(tweets, authors)
        )
        # Only the other author's tweet lands.
        assert result["inserted_by_platform"]["twitter"] == 1

        async with db_pool.acquire() as conn:
            count = await conn.fetchval(
                "SELECT COUNT(*) FROM sources WHERE platform = 'twitter' AND url_or_handle = $1",
                _author_url(authors[0]["id"]),
            )
        assert count == 1

    async def test_analyst_rename_survives_the_account_renaming_itself(
        self,
        db_pool,
        redis_conn,
        make_topic,
        authors,
        tweets,
        guard_key,
        discovered_source_cleanup,
    ):
        topic_id = await make_topic(name="X Search Source Topic", keywords=["IAF"])
        await _poll_once(
            db_pool, redis_conn, topic_id, guard_key, _search_response(tweets, authors)
        )
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE sources SET name = 'Handler, op LEH' "
                "WHERE platform = 'twitter' AND url_or_handle = $1",
                _author_url(authors[0]["id"]),
            )

        renamed = [{**authors[0], "username": "border_watch_in"}, authors[1]]
        fresh = [{**t, "text": t["text"] + " again", "id": t["id"] + "2"} for t in tweets]
        await _poll_once(db_pool, redis_conn, topic_id, guard_key, _search_response(fresh, renamed))

        async with db_pool.acquire() as conn:
            name = await conn.fetchval(
                "SELECT name FROM sources WHERE platform = 'twitter' AND url_or_handle = $1",
                _author_url(authors[0]["id"]),
            )
        assert name == "Handler, op LEH"


class TestSourceListMarksDiscoveredRows:
    async def test_org_source_list_says_which_rows_were_discovered(
        self,
        db_pool,
        redis_conn,
        make_topic,
        make_source,
        authors,
        tweets,
        guard_key,
        discovered_source_cleanup,
    ):
        """The UI badges a discovered row instead of warning it has no topic."""
        from anveshak.api.db.sources import list_sources_by_org

        own_id = await _register_by_hand(db_pool, make_source, authors[0], org_id=TEST_ORG_ID)
        topic_id = await make_topic(name="X Search Source Topic", keywords=["IAF"])
        await _poll_once(
            db_pool, redis_conn, topic_id, guard_key, _search_response(tweets, authors)
        )

        async with db_pool.acquire() as conn:
            items, _ = await list_sources_by_org(conn, TEST_ORG_ID, limit=500)
        by_handle = {i["url_or_handle"]: i for i in items if i["platform"] == "twitter"}
        assert by_handle[_author_url(authors[0]["id"])]["id"] == own_id
        assert by_handle[_author_url(authors[0]["id"])]["discovered"] is False
        assert by_handle[_author_url(authors[1]["id"])]["discovered"] is True
        assert by_handle[_author_url(authors[1]["id"])]["topic_links_count"] == 0
