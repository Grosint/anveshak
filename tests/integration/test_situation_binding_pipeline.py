"""Situation Binding, from seeded clusters to the list route - issues #60, #61.

Seam 1 of the Situation spec: seed a real database with sources, dated
content, Narrative Clusters and the identifiers extracted from their items;
run the binding job; then ask the API what an analyst sees.

The Youth Grievance shape is the reason this exists. One story was split
across three clusters whose centroids sit too far apart for any similarity
threshold to join, yet they share a UPI ID, a Telegram handle and a phone
number. Their independent source counts of 10, 8 and 7 overlap, so the story's
real breadth is the distinct sources across all three, not the sum.

After asserting, the list response is written to a committed fixture that the
frontend component test renders, so a renamed field fails the frontend suite
rather than leaving it green against a payload the server no longer produces.

Requires: Docker Compose (PostgreSQL). Run: make test-integration
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, AsyncIterator, Iterator

import asyncpg
import httpx
import pytest
import structlog
import structlog.testing
from anveshak.api.auth.jwt import create_access_token
from anveshak.api.db.pool import get_db
from anveshak.api.main import app
from anveshak.db import DBConnection
from structlog.typing import EventDict

from tests.conftest import TEST_ORG_ID

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

TEST_LABELS = {"classification": "OPEN", "domain": "osint", "owner_org": "anveshak"}
OTHER_ORG_ID = "org-situation-binding-other"

FRONTEND_FIXTURE = (
    Path(__file__).resolve().parents[2]
    / "frontend"
    / "src"
    / "test"
    / "fixtures"
    / "situations.json"
)

# Publication Times from the recorded arc: convergence in May, spread through
# June, the public call at the end of July.
_MAY = datetime(2026, 5, 19, 9, 0, tzinfo=UTC)
_JUNE = datetime(2026, 6, 14, 9, 0, tzinfo=UTC)
_JULY = datetime(2026, 7, 30, 9, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Seeding
# ---------------------------------------------------------------------------


async def _make_cluster(
    conn: DBConnection,
    topic_id: str,
    *,
    label: str,
    source_ids: list[str],
    published_at: datetime,
    identifiers: list[tuple[str, str]],
    org_id: str = TEST_ORG_ID,
    content_quality: str = "good",
) -> str:
    """A cluster with one item per source, as clustering would leave it.

    The identifiers are extracted from the cluster's first item, which is how
    a shared UPI ID actually arrives: in one post, not smeared across all.
    """
    cluster_id = str(uuid.uuid4())
    await conn.execute(
        """
        INSERT INTO narrative_clusters (
            id, topic_id, label, item_count, independent_source_count,
            created_at, updated_at, labels
        )
        VALUES ($1, $2, $3, $4, $4, NOW(), NOW(), $5::jsonb)
        """,
        cluster_id,
        topic_id,
        label,
        len(source_ids),
        TEST_LABELS,
    )
    item_ids = []
    for i, source_id in enumerate(source_ids):
        item_id = str(uuid.uuid4())
        text = f"{label} item {i} {item_id}"
        await conn.execute(
            """
            INSERT INTO content_items (
                id, topic_id, source_id, narrative_cluster_id, org_id,
                raw_text, clean_text, content_hash, captured_at,
                published_at, labels, content_quality, quality_gate, quality_ruleset
            )
            VALUES ($1, $2, $3, $4, $5, $6, $6, $7, NOW(), $8, $9::jsonb, $10, 'fixture', 'test:fixture')
            """,
            item_id,
            topic_id,
            source_id,
            cluster_id,
            org_id,
            text,
            hashlib.sha256(text.encode()).hexdigest(),
            published_at,
            TEST_LABELS,
            content_quality,
        )
        item_ids.append(item_id)

    for entity_type, entity_text in identifiers:
        await conn.execute(
            """
            INSERT INTO extracted_entities (
                id, content_item_id, entity_type, entity_text, labels
            )
            VALUES ($1, $2, $3, $4, $5::jsonb)
            """,
            str(uuid.uuid4()),
            item_ids[0],
            entity_type,
            entity_text,
            TEST_LABELS,
        )
    return cluster_id


@pytest.fixture
async def sources(make_source) -> list[str]:
    return [await make_source(name=f"Test Source situation {i}") for i in range(15)]


@pytest.fixture
async def youth_grievance(db_pool, make_topic, sources) -> dict[str, Any]:
    """Three clusters telling one story, sharing identifiers pairwise.

    A and B share a UPI ID. B and C share a Telegram handle and a phone. All
    three cite the same news domain. No pair shares everything, so the story
    is one Situation only if binding is transitive across the chain.
    """
    topic_id = await make_topic(name="Integration Test Topic situation youth")
    async with db_pool.acquire() as conn:
        a = await _make_cluster(
            conn,
            topic_id,
            label="Youth Grievance: cjp",
            source_ids=sources[0:10],
            published_at=_MAY,
            identifiers=[("UPI", "cjpfund@okaxis"), ("URL_DOMAIN", "thehindu.com")],
        )
        b = await _make_cluster(
            conn,
            topic_id,
            label="Student Grievance Movement Expansion",
            source_ids=sources[5:13],
            published_at=_JUNE,
            identifiers=[
                ("UPI", "cjpfund@okaxis"),
                ("TELEGRAM_HANDLE", "@cjp_official_updates"),
                ("PHONE_IN", "+919876543210"),
                ("URL_DOMAIN", "thehindu.com"),
            ],
        )
        c = await _make_cluster(
            conn,
            topic_id,
            label="Protests against education policy reforms",
            source_ids=sources[8:15],
            published_at=_JULY,
            identifiers=[
                ("TELEGRAM_HANDLE", "@cjp_official_updates"),
                ("PHONE_IN", "+919876543210"),
                ("URL_DOMAIN", "thehindu.com"),
            ],
        )
    return {"topic_id": topic_id, "clusters": {a, b, c}}


@pytest.fixture
async def other_org(db_pool) -> AsyncIterator[str]:
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO organizations (id, name, slug, is_active, created_at, "
            "updated_at, labels) VALUES ($1, $1, $1, true, NOW(), NOW(), $2::jsonb) "
            "ON CONFLICT (id) DO NOTHING",
            OTHER_ORG_ID,
            TEST_LABELS,
        )
    yield OTHER_ORG_ID
    async with db_pool.acquire() as conn:
        await conn.execute("DELETE FROM organizations WHERE id = $1", OTHER_ORG_ID)


@pytest.fixture
async def client(db_pool: asyncpg.Pool) -> AsyncIterator[httpx.AsyncClient]:
    """The real application against the test database, lifespan not run."""

    async def _override_get_db() -> AsyncIterator[DBConnection]:
        async with db_pool.acquire() as conn:
            yield conn

    app.dependency_overrides[get_db] = _override_get_db
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://seam") as http:
        yield http
    app.dependency_overrides.pop(get_db, None)


def _auth(org_id: str) -> dict[str, str]:
    token = create_access_token(
        subject=f"user-{org_id}", username=f"analyst@{org_id}", role="analyst", org_id=org_id
    )
    return {"Authorization": f"Bearer {token}"}


class RecordingQueue:
    """Stands in for the worker's ArqRedis: records jobs instead of queueing them.

    Draining runs each recorded job through the function the analyst worker
    registers under that name, so a job enqueued under a name the worker does
    not know fails here rather than sitting in Redis forever.
    """

    def __init__(self) -> None:
        self.jobs: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    async def enqueue_job(self, name: str, *args: Any, **kwargs: Any) -> None:
        # Enqueue options, such as _queue_name and _job_id, are ARQ's, not the job's.
        kwargs = {k: v for k, v in kwargs.items() if not k.startswith("_")}
        self.jobs.append((name, args, kwargs))

    def named(self, name: str) -> list[tuple[Any, ...]]:
        return [args for job, args, _ in self.jobs if job == name]

    async def drain(self, db_pool: asyncpg.Pool) -> None:
        from anveshak.analyst.jobs import ControlWorkerSettings

        registered = {
            getattr(f, "name", None) or getattr(f, "__name__"): getattr(f, "coroutine", f)
            for f in ControlWorkerSettings.functions
        }
        jobs, self.jobs = self.jobs, []
        for name, args, kwargs in jobs:
            await registered[name]({"db_pool": db_pool, "redis": self}, *args, **kwargs)


async def _bind(db_pool: asyncpg.Pool, topic_id: str) -> RecordingQueue:
    from anveshak.analyst.jobs import bind_situations_job

    queue = RecordingQueue()
    await bind_situations_job({"db_pool": db_pool, "redis": queue}, topic_id)
    return queue


async def _bind_and_name(db_pool: asyncpg.Pool, topic_id: str) -> RecordingQueue:
    """A binding pass, then every job it chained, as the worker would run them."""
    queue = await _bind(db_pool, topic_id)
    jobs = list(queue.jobs)
    await queue.drain(db_pool)
    queue.jobs = jobs
    return queue


async def _list(client: httpx.AsyncClient, topic_id: str, org_id: str = TEST_ORG_ID):
    return await client.get(f"/api/v1/topics/{topic_id}/situations", headers=_auth(org_id))


async def _members(db_pool: asyncpg.Pool, situation_id: str) -> set[str]:
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT cluster_id FROM situation_clusters WHERE situation_id = $1", situation_id
        )
    return {r["cluster_id"] for r in rows}


# ---------------------------------------------------------------------------
# The Youth Grievance arc
# ---------------------------------------------------------------------------


class TestYouthGrievanceBindsIntoOneSituation:
    async def test_the_three_clusters_bind_into_one_situation(
        self, db_pool, client, youth_grievance
    ):
        await _bind(db_pool, youth_grievance["topic_id"])

        response = await _list(client, youth_grievance["topic_id"])

        assert response.status_code == 200
        situations = response.json()
        assert len(situations) == 1
        assert situations[0]["cluster_count"] == 3
        assert await _members(db_pool, situations[0]["id"]) == youth_grievance["clusters"]

    async def test_pooled_source_count_is_distinct_sources_not_the_sum(
        self, db_pool, client, youth_grievance
    ):
        """10, 8 and 7 overlap. Summed they claim 25; there are 15."""
        await _bind(db_pool, youth_grievance["topic_id"])

        situation = (await _list(client, youth_grievance["topic_id"])).json()[0]

        assert situation["independent_source_count"] == 15

    async def test_the_situation_is_unnamed_rather_than_borrowing_a_cluster_label(
        self, db_pool, client, youth_grievance
    ):
        await _bind(db_pool, youth_grievance["topic_id"])

        situation = (await _list(client, youth_grievance["topic_id"])).json()[0]

        assert situation["name"] is None
        assert situation["named_at"] is None

    async def test_member_narratives_are_listed_as_drill_down_detail(
        self, db_pool, client, youth_grievance
    ):
        """Cluster labels appear as the Situation's members, never as its name."""
        await _bind(db_pool, youth_grievance["topic_id"])

        situation = (await _list(client, youth_grievance["topic_id"])).json()[0]

        assert {n["id"] for n in situation["narratives"]} == youth_grievance["clusters"]
        assert {n["label"] for n in situation["narratives"]} == {
            "Youth Grievance: cjp",
            "Student Grievance Movement Expansion",
            "Protests against education policy reforms",
        }
        assert situation["name"] is None

    async def test_the_response_carries_labels(self, db_pool, client, youth_grievance):
        await _bind(db_pool, youth_grievance["topic_id"])

        situation = (await _list(client, youth_grievance["topic_id"])).json()[0]

        assert situation["labels"]["classification"] == "OPEN"
        assert situation["labels"]["topic_id"] == youth_grievance["topic_id"]

    async def test_a_second_pass_keeps_the_same_situation(self, db_pool, client, youth_grievance):
        await _bind(db_pool, youth_grievance["topic_id"])
        first = (await _list(client, youth_grievance["topic_id"])).json()

        await _bind(db_pool, youth_grievance["topic_id"])
        second = (await _list(client, youth_grievance["topic_id"])).json()

        assert [s["id"] for s in second] == [s["id"] for s in first]
        assert second[0]["cluster_count"] == 3

    async def test_another_organisation_sees_no_situations(
        self, db_pool, client, youth_grievance, other_org
    ):
        await _bind(db_pool, youth_grievance["topic_id"])

        response = await _list(client, youth_grievance["topic_id"], org_id=other_org)

        assert response.status_code == 404
        assert response.json() == {"detail": "Topic not found"}

    async def test_the_response_is_written_for_the_frontend_test(
        self, db_pool, client, youth_grievance
    ):
        """The frontend renders the payload this route really produces.

        Values that change per run are pinned so the committed file only
        changes when the contract does.
        """
        await _bind(db_pool, youth_grievance["topic_id"])
        situations = (await _list(client, youth_grievance["topic_id"])).json()

        for i, situation in enumerate(situations, start=1):
            situation["id"] = f"situation-{i}"
            situation["topic_id"] = "topic-youth-grievance"
            situation["labels"]["topic_id"] = "topic-youth-grievance"
            situation["created_at"] = "2026-07-30T09:00:00Z"
            for j, narrative in enumerate(situation["narratives"], start=1):
                narrative["id"] = f"narrative-{i}-{j}"

        FRONTEND_FIXTURE.parent.mkdir(parents=True, exist_ok=True)
        FRONTEND_FIXTURE.write_text(json.dumps(situations, indent=2, sort_keys=True) + "\n")


# ---------------------------------------------------------------------------
# Binding weights, exercised by varying the seed
# ---------------------------------------------------------------------------


class TestBindingWeights:
    async def test_a_pair_sharing_only_url_domains_stays_two_situations(
        self, db_pool, client, make_topic, sources
    ):
        """Every cluster in a Watch Space cites the same few news domains."""
        topic_id = await make_topic(name="Integration Test Topic situation domains")
        domains = [("URL_DOMAIN", d) for d in ("thehindu.com", "ndtv.com", "bbc.com")]
        async with db_pool.acquire() as conn:
            for label, chunk in (("first", sources[0:3]), ("second", sources[3:6])):
                await _make_cluster(
                    conn,
                    topic_id,
                    label=label,
                    source_ids=chunk,
                    published_at=_MAY,
                    identifiers=domains,
                )

        await _bind(db_pool, topic_id)
        situations = (await _list(client, topic_id)).json()

        assert len(situations) == 2
        assert [s["cluster_count"] for s in situations] == [1, 1]

    async def test_a_pair_sharing_a_upi_id_becomes_one_situation(
        self, db_pool, client, make_topic, sources
    ):
        topic_id = await make_topic(name="Integration Test Topic situation upi")
        async with db_pool.acquire() as conn:
            for label, chunk in (("first", sources[0:3]), ("second", sources[3:6])):
                await _make_cluster(
                    conn,
                    topic_id,
                    label=label,
                    source_ids=chunk,
                    published_at=_MAY,
                    identifiers=[("UPI", "yuvamorcha.donate@ybl")],
                )

        await _bind(db_pool, topic_id)
        situations = (await _list(client, topic_id)).json()

        assert len(situations) == 1
        assert situations[0]["cluster_count"] == 2
        assert situations[0]["independent_source_count"] == 6

    async def test_a_spelling_the_extractor_never_writes_does_not_bind(
        self, db_pool, client, make_topic, sources
    ):
        """UPI_ID is a spelling no extractor writes, though a seed once did (#67)."""
        topic_id = await make_topic(name="Integration Test Topic situation vocabulary")
        async with db_pool.acquire() as conn:
            for label, chunk in (("first", sources[0:3]), ("second", sources[3:6])):
                await _make_cluster(
                    conn,
                    topic_id,
                    label=label,
                    source_ids=chunk,
                    published_at=_MAY,
                    identifiers=[("UPI_ID", "cjpfund@okaxis")],
                )

        await _bind(db_pool, topic_id)

        assert len((await _list(client, topic_id)).json()) == 2

    async def test_a_shared_identifier_does_not_bind_across_topics(
        self, db_pool, client, make_topic, sources
    ):
        """A Situation never spans Topics. A Case owns that reach."""
        first = await make_topic(name="Integration Test Topic situation topic one")
        second = await make_topic(name="Integration Test Topic situation topic two")
        async with db_pool.acquire() as conn:
            for topic_id, chunk in ((first, sources[0:3]), (second, sources[3:6])):
                await _make_cluster(
                    conn,
                    topic_id,
                    label="shared",
                    source_ids=chunk,
                    published_at=_MAY,
                    identifiers=[("UPI", "shared@okaxis")],
                )

        await _bind(db_pool, first)
        await _bind(db_pool, second)

        for topic_id in (first, second):
            situations = (await _list(client, topic_id)).json()
            assert [s["cluster_count"] for s in situations] == [1]

    async def test_a_topic_with_no_clusters_lists_nothing(self, db_pool, client, make_topic):
        topic_id = await make_topic(name="Integration Test Topic situation empty")

        await _bind(db_pool, topic_id)
        response = await _list(client, topic_id)

        assert response.status_code == 200
        assert response.json() == []

    async def test_shared_public_identifiers_alone_stay_two_situations(
        self, db_pool, client, make_topic, sources
    ):
        """A news domain plus the same outlets' public handles is not one story."""
        topic_id = await make_topic(name="Integration Test Topic situation public")
        public = [
            ("URL_DOMAIN", "thehindu.com"),
            ("IFSC", "SBIN0000001"),
            ("X_HANDLE", "@the_hindu"),
            ("INSTAGRAM_HANDLE", "@thehindu"),
            ("FACEBOOK_HANDLE", "thehindu"),
        ]
        async with db_pool.acquire() as conn:
            for label, chunk in (("first", sources[0:3]), ("second", sources[3:6])):
                await _make_cluster(
                    conn,
                    topic_id,
                    label=label,
                    source_ids=chunk,
                    published_at=_MAY,
                    identifiers=public,
                )

        await _bind(db_pool, topic_id)

        assert len((await _list(client, topic_id)).json()) == 2

    async def test_identifiers_on_low_quality_content_do_not_bind(
        self, db_pool, client, make_topic, sources
    ):
        """An item too poor to cluster is too poor to join two stories."""
        topic_id = await make_topic(name="Integration Test Topic situation quality")
        async with db_pool.acquire() as conn:
            await _make_cluster(
                conn,
                topic_id,
                label="first",
                source_ids=sources[0:3],
                published_at=_MAY,
                identifiers=[("UPI", "spam@okaxis")],
            )
            await _make_cluster(
                conn,
                topic_id,
                label="second",
                source_ids=sources[3:6],
                published_at=_MAY,
                identifiers=[("UPI", "spam@okaxis")],
                content_quality="low_quality",
            )

        await _bind(db_pool, topic_id)

        assert len((await _list(client, topic_id)).json()) == 2


# ---------------------------------------------------------------------------
# What the list counts and shows
# ---------------------------------------------------------------------------


class TestListedFigures:
    async def _upi_pair(self, db_pool, make_topic, sources, name: str) -> tuple[str, str, str]:
        topic_id = await make_topic(name=f"Integration Test Topic situation {name}")
        async with db_pool.acquire() as conn:
            first = await _make_cluster(
                conn,
                topic_id,
                label="first",
                source_ids=sources[0:3],
                published_at=_MAY,
                identifiers=[("UPI", f"{name}@okaxis")],
            )
            second = await _make_cluster(
                conn,
                topic_id,
                label="second",
                source_ids=sources[3:6],
                published_at=_MAY,
                identifiers=[("UPI", f"{name}@okaxis")],
            )
        return topic_id, first, second

    async def test_a_near_duplicate_carried_by_another_source_is_not_independent(
        self, db_pool, client, make_topic, sources
    ):
        """The same rule as a cluster's own count, applied across the union."""
        topic_id, first, second = await self._upi_pair(db_pool, make_topic, sources, "neardup")
        async with db_pool.acquire() as conn:
            original = await conn.fetchval(
                "SELECT id FROM content_items WHERE narrative_cluster_id = $1 LIMIT 1", first
            )
            copy = await conn.fetchval(
                "SELECT id FROM content_items WHERE narrative_cluster_id = $1 LIMIT 1", second
            )
            # Pairs are stored with the lexically smaller id on the 'a' side,
            # and the 'b' side is the copy that stops counting. Each source
            # here carries one item, so either way one source drops out.
            a, b = sorted([original, copy])
            await conn.execute(
                "INSERT INTO near_duplicates (content_item_a_id, content_item_b_id, "
                "similarity_score) VALUES ($1, $2, 0.97)",
                a,
                b,
            )

        await _bind(db_pool, topic_id)
        situation = (await _list(client, topic_id)).json()[0]

        assert situation["cluster_count"] == 2
        assert situation["independent_source_count"] == 5

    async def test_a_situation_whose_clusters_are_all_archived_is_not_listed(
        self, db_pool, client, make_topic, sources
    ):
        topic_id, first, second = await self._upi_pair(db_pool, make_topic, sources, "archived")
        await _bind(db_pool, topic_id)
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE narrative_clusters SET archived_at = NOW() WHERE id = ANY($1::text[])",
                [first, second],
            )

        assert (await _list(client, topic_id)).json() == []

    async def test_a_situation_row_of_another_organisation_is_never_listed(
        self, db_pool, client, make_topic, sources, other_org
    ):
        """Defence in depth: the SQL filters on the caller's organisation.

        A row whose org_id disagrees with its Topic cannot be produced by the
        binding job. Planted by hand, it must still not reach the caller.
        """
        topic_id, first, second = await self._upi_pair(db_pool, make_topic, sources, "planted")
        await _bind(db_pool, topic_id)
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE situations SET org_id = $2 WHERE topic_id = $1", topic_id, other_org
            )

        listed = (await _list(client, topic_id)).json()

        # Restored before teardown, or the planted row pins the other
        # organisation and its fixture cannot delete it.
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE situations SET org_id = $2 WHERE topic_id = $1", topic_id, TEST_ORG_ID
            )
        assert listed == []


# ---------------------------------------------------------------------------
# Membership across passes - issue #61
# ---------------------------------------------------------------------------


async def _situation_of(db_pool: asyncpg.Pool, cluster_id: str) -> str | None:
    async with db_pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT situation_id FROM situation_clusters WHERE cluster_id = $1", cluster_id
        )


async def _situation_row(db_pool: asyncpg.Pool, situation_id: str) -> asyncpg.Record | None:
    async with db_pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT id, archived_at FROM situations WHERE id = $1", situation_id
        )


async def _cluster_by_label(db_pool: asyncpg.Pool, topic_id: str, label: str) -> str:
    async with db_pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT id FROM narrative_clusters WHERE topic_id = $1 AND label = $2",
            topic_id,
            label,
        )


async def _drop_identifier(db_pool: asyncpg.Pool, cluster_id: str, entity_text: str) -> None:
    """Re-extraction no longer finds the identifier in this cluster's items."""
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            DELETE FROM extracted_entities ee
            USING content_items ci
            WHERE ee.content_item_id = ci.id
              AND ci.narrative_cluster_id = $1
              AND ee.entity_text = $2
            """,
            cluster_id,
            entity_text,
        )


async def _add_identifier(
    db_pool: asyncpg.Pool, cluster_id: str, entity_type: str, entity_text: str
) -> None:
    async with db_pool.acquire() as conn:
        item_id = await conn.fetchval(
            "SELECT id FROM content_items WHERE narrative_cluster_id = $1 ORDER BY id LIMIT 1",
            cluster_id,
        )
        await conn.execute(
            "INSERT INTO extracted_entities (id, content_item_id, entity_type, entity_text, "
            "labels) VALUES ($1, $2, $3, $4, $5::jsonb)",
            str(uuid.uuid4()),
            item_id,
            entity_type,
            entity_text,
            TEST_LABELS,
        )


class TestMembershipIsRecomputedEachPass:
    async def test_a_cluster_that_no_longer_meets_threshold_leaves_its_situation(
        self, db_pool, client, youth_grievance
    ):
        """C was bound to B by a Telegram handle and a phone. Both are gone."""
        topic_id = youth_grievance["topic_id"]
        await _bind(db_pool, topic_id)
        (situation,) = (await _list(client, topic_id)).json()
        c = await _cluster_by_label(db_pool, topic_id, "Protests against education policy reforms")
        await _drop_identifier(db_pool, c, "@cjp_official_updates")
        await _drop_identifier(db_pool, c, "+919876543210")

        await _bind(db_pool, topic_id)

        assert await _members(db_pool, situation["id"]) == youth_grievance["clusters"] - {c}
        assert await _situation_of(db_pool, c) not in (None, situation["id"])
        listed = {s["id"]: s["cluster_count"] for s in (await _list(client, topic_id)).json()}
        assert listed[situation["id"]] == 2
        assert sorted(listed.values()) == [1, 2]

    async def test_a_situation_that_keeps_members_keeps_its_id(
        self, db_pool, client, youth_grievance
    ):
        topic_id = youth_grievance["topic_id"]
        await _bind(db_pool, topic_id)
        (before,) = (await _list(client, topic_id)).json()
        a = await _cluster_by_label(db_pool, topic_id, "Youth Grievance: cjp")
        await _drop_identifier(db_pool, a, "cjpfund@okaxis")

        await _bind(db_pool, topic_id)

        assert a not in await _members(db_pool, before["id"])
        assert len(await _members(db_pool, before["id"])) == 2
        assert before["id"] in {s["id"] for s in (await _list(client, topic_id)).json()}

    async def test_a_situation_whose_membership_empties_is_archived_not_deleted(
        self, db_pool, client, make_topic, sources
    ):
        topic_id = await make_topic(name="Integration Test Topic situation emptied")
        async with db_pool.acquire() as conn:
            clusters = [
                await _make_cluster(
                    conn,
                    topic_id,
                    label=label,
                    source_ids=chunk,
                    published_at=_MAY,
                    identifiers=[("UPI", "emptied@okaxis")],
                )
                for label, chunk in (("first", sources[0:3]), ("second", sources[3:6]))
            ]
        await _bind(db_pool, topic_id)
        (situation,) = (await _list(client, topic_id)).json()
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE narrative_clusters SET archived_at = NOW() WHERE id = ANY($1::text[])",
                clusters,
            )

        await _bind(db_pool, topic_id)

        row = await _situation_row(db_pool, situation["id"])
        assert row is not None
        assert row["archived_at"] is not None
        # The rows stay as the record of what the archived story held.
        assert await _members(db_pool, situation["id"]) == set(clusters)
        assert (await _list(client, topic_id)).json() == []

    async def test_two_situations_whose_clusters_come_to_bind_stay_two(
        self, db_pool, client, make_topic, sources
    ):
        """Two one-cluster Situations whose clusters come to share a UPI ID.

        Joining them would merge whole Situations and decide whose name wins,
        which ADR 0008 leaves undesigned. Neither cluster's score fell, so
        neither leaves, and both Situations keep their ids.
        """
        topic_id = await make_topic(name="Integration Test Topic situation joined")
        async with db_pool.acquire() as conn:
            first, second = [
                await _make_cluster(
                    conn,
                    topic_id,
                    label=label,
                    source_ids=chunk,
                    published_at=_MAY,
                    identifiers=[],
                )
                for label, chunk in (("first", sources[0:3]), ("second", sources[3:6]))
            ]
        await _bind(db_pool, topic_id)
        before = {await _situation_of(db_pool, first), await _situation_of(db_pool, second)}
        for cluster_id in (first, second):
            await _add_identifier(db_pool, cluster_id, "UPI", "joined@okaxis")

        await _bind(db_pool, topic_id)

        assert {s["id"] for s in (await _list(client, topic_id)).json()} == before

    async def test_a_departing_cluster_joins_the_situation_it_now_binds_to(
        self, db_pool, client, make_topic, sources
    ):
        """C leaves A's Situation and binds to D, which already has one."""
        topic_id = await make_topic(name="Integration Test Topic situation rejoin")
        async with db_pool.acquire() as conn:
            a, c, d = [
                await _make_cluster(
                    conn,
                    topic_id,
                    label=label,
                    source_ids=chunk,
                    published_at=_MAY,
                    identifiers=ids,
                )
                for label, chunk, ids in (
                    ("a", sources[0:3], [("UPI", "left@okaxis")]),
                    ("c", sources[3:6], [("UPI", "left@okaxis")]),
                    ("d", sources[6:9], []),
                )
            ]
        await _bind(db_pool, topic_id)
        original, other = await _situation_of(db_pool, a), await _situation_of(db_pool, d)
        assert original is not None and other is not None
        await _drop_identifier(db_pool, c, "left@okaxis")
        await _add_identifier(db_pool, c, "PHONE_IN", "+919800000000")
        await _add_identifier(db_pool, d, "PHONE_IN", "+919800000000")

        await _bind(db_pool, topic_id)

        assert await _members(db_pool, original) == {a}
        assert await _members(db_pool, other) == {c, d}

    async def test_an_archived_situation_stays_archived_on_later_passes(
        self, db_pool, client, make_topic, sources
    ):
        """archived_at is set once, so the date a story fell away is kept."""
        topic_id = await make_topic(name="Integration Test Topic situation rearchive")
        async with db_pool.acquire() as conn:
            cluster = await _make_cluster(
                conn,
                topic_id,
                label="only",
                source_ids=sources[0:3],
                published_at=_MAY,
                identifiers=[],
            )
        await _bind(db_pool, topic_id)
        situation_id = await _situation_of(db_pool, cluster)
        assert situation_id is not None
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE narrative_clusters SET archived_at = NOW() WHERE id = $1", cluster
            )
        await _bind(db_pool, topic_id)
        archived = await _situation_row(db_pool, situation_id)
        assert archived is not None
        first = archived["archived_at"]
        assert first is not None

        await _bind(db_pool, topic_id)

        rebound = await _situation_row(db_pool, situation_id)
        assert rebound is not None
        assert rebound["archived_at"] == first


class _ModuleEvents(Sequence[EventDict]):
    """The captured events one module logged, read live as the test runs.

    capture_logs() records every logger in the process: an API request in the
    same test logs auth events too. The module's logger is rebound with a tag,
    and only tagged events are kept.
    """

    def __init__(self, logs: list[EventDict], module: str) -> None:
        self._logs, self._module = logs, module

    def _events(self) -> list[EventDict]:
        return [
            {k: v for k, v in e.items() if k != "_module"}
            for e in self._logs
            if e.get("_module") == self._module
        ]

    def __getitem__(self, index):  # type: ignore[override]
        return self._events()[index]

    def __len__(self) -> int:
        return len(self._events())


@contextmanager
def _module_logs(monkeypatch, module) -> Iterator[_ModuleEvents]:
    with structlog.testing.capture_logs() as logs:
        tagged = structlog.get_logger(module.__name__).bind(_module=module.__name__)
        monkeypatch.setattr(module, "log", tagged)
        yield _ModuleEvents(logs, module.__name__)


@pytest.fixture
def bind_logs(monkeypatch) -> Iterator[_ModuleEvents]:
    """Events the binding pass logs, and only those."""
    from anveshak.analyst import situations

    with _module_logs(monkeypatch, situations) as logs:
        yield logs


class TestDeclineLog:
    async def test_a_declined_pair_is_logged_with_its_score_against_threshold(
        self, db_pool, make_topic, sources, bind_logs
    ):
        """A shared domain is a candidate pair that cannot bind on its own."""
        topic_id = await make_topic(name="Integration Test Topic situation decline")
        async with db_pool.acquire() as conn:
            first, second = [
                await _make_cluster(
                    conn,
                    topic_id,
                    label=label,
                    source_ids=chunk,
                    published_at=_MAY,
                    identifiers=[("URL_DOMAIN", "thehindu.com")],
                )
                for label, chunk in (("first", sources[0:3]), ("second", sources[3:6]))
            ]

        await _bind(db_pool, topic_id)

        declined = [e for e in bind_logs if e["event"] == "situations.bind.declined"]
        assert len(declined) == 1
        entry = declined[0]
        assert entry["log_level"] == "info"
        assert entry["topic_id"] == topic_id
        assert {entry["cluster_a"], entry["cluster_b"]} == {first, second}
        assert entry["shared_types"] == ["URL_DOMAIN"]
        assert entry["score"] < entry["threshold"]

    async def test_a_bound_pair_is_not_logged_as_declined(
        self, db_pool, youth_grievance, bind_logs
    ):
        """A-C share only a domain, yet bind through B. That is no split."""
        await _bind(db_pool, youth_grievance["topic_id"])

        assert [e for e in bind_logs if e["event"] == "situations.bind.declined"] == []
        bind_events = [e["event"] for e in bind_logs if e["event"].startswith("situations.bind.")]
        assert bind_events[-1] == "situations.bind.done"


# ---------------------------------------------------------------------------
# Naming - issue #62
# ---------------------------------------------------------------------------

NAMED_FRONTEND_FIXTURE = FRONTEND_FIXTURE.with_name("situations_named.json")


class FakeModel:
    """The model behind the naming job. No test here calls a real one.

    Each call takes the next reply. A reply that is an exception is raised,
    as a refused or unreachable provider would.
    """

    def __init__(self) -> None:
        self.replies: list[str | Exception] = []
        self.prompts: list[str] = []

    def answer(self, name: str) -> None:
        self.replies.append(json.dumps({"name": name}))

    async def generate(self, prompt: str, **_: Any) -> str:
        self.prompts.append(prompt)
        if not self.replies:
            raise AssertionError("the naming job called the model more times than expected")
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.fixture
def model(monkeypatch) -> FakeModel:
    from anveshak.analyst import situation_naming

    fake = FakeModel()
    monkeypatch.setattr(situation_naming, "generate", fake.generate)
    return fake


@pytest.fixture
def naming_logs(monkeypatch) -> Iterator[_ModuleEvents]:
    """Events the naming job logs, and only those."""
    from anveshak.analyst import situation_naming

    with _module_logs(monkeypatch, situation_naming) as logs:
        yield logs


async def _add_bound_cluster(
    db_pool: asyncpg.Pool, topic_id: str, label: str, source_ids: list[str]
) -> str:
    """A later cluster carrying the Youth Grievance UPI ID, so it binds in."""
    async with db_pool.acquire() as conn:
        return await _make_cluster(
            conn,
            topic_id,
            label=label,
            source_ids=source_ids,
            published_at=_JULY,
            identifiers=[("UPI", "cjpfund@okaxis")],
        )


async def _archive_cluster(db_pool: asyncpg.Pool, cluster_id: str) -> None:
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE narrative_clusters SET archived_at = NOW() WHERE id = $1", cluster_id
        )


class TestNaming:
    async def test_a_newly_bound_situation_is_named_and_frozen(
        self, db_pool, client, youth_grievance, model
    ):
        model.answer("Campus reading circles harden into a dated public call")

        await _bind_and_name(db_pool, youth_grievance["topic_id"])

        (situation,) = (await _list(client, youth_grievance["topic_id"])).json()
        assert situation["name"] == "Campus reading circles harden into a dated public call"
        assert situation["named_at"] is not None
        assert situation["former_names"] == []

    async def test_the_name_is_chosen_over_the_full_membership(
        self, db_pool, youth_grievance, model
    ):
        """One call, and every member cluster's content is in front of it."""
        model.answer("Campus reading circles harden into a dated public call")

        await _bind_and_name(db_pool, youth_grievance["topic_id"])

        (prompt,) = model.prompts
        for label in (
            "Youth Grievance: cjp",
            "Student Grievance Movement Expansion",
            "Protests against education policy reforms",
        ):
            assert f"{label} item" in prompt

    async def test_the_name_survives_a_second_binding_pass_unchanged(
        self, db_pool, client, youth_grievance, model
    ):
        model.answer("Campus reading circles harden into a dated public call")
        await _bind_and_name(db_pool, youth_grievance["topic_id"])
        (first,) = (await _list(client, youth_grievance["topic_id"])).json()

        model.answer("A different name the model would give today")
        queue = await _bind_and_name(db_pool, youth_grievance["topic_id"])

        (second,) = (await _list(client, youth_grievance["topic_id"])).json()
        assert second["name"] == first["name"]
        assert second["named_at"] == first["named_at"]
        assert second["former_names"] == []
        assert queue.named("name_situation_job") == []
        assert len(model.prompts) == 1

    async def test_turnover_below_the_fraction_keeps_the_name(
        self, db_pool, client, youth_grievance, model, sources
    ):
        """One cluster joining three is a turnover of 1/4, under the 0.5 default."""
        topic_id = youth_grievance["topic_id"]
        model.answer("Campus reading circles harden into a dated public call")
        await _bind_and_name(db_pool, topic_id)

        await _add_bound_cluster(db_pool, topic_id, "Fourth cluster", sources[0:2])
        await _bind_and_name(db_pool, topic_id)

        (situation,) = (await _list(client, topic_id)).json()
        assert situation["cluster_count"] == 4
        assert situation["name"] == "Campus reading circles harden into a dated public call"
        assert len(model.prompts) == 1

    async def test_turnover_past_the_fraction_renames_and_keeps_the_old_name(
        self, db_pool, client, youth_grievance, model, sources
    ):
        """Two of three named clusters fall away and two new ones join.

        One cluster of five is shared, a turnover of 0.8.
        """
        topic_id = youth_grievance["topic_id"]
        model.answer("Campus reading circles harden into a dated public call")
        await _bind_and_name(db_pool, topic_id)
        (named,) = (await _list(client, topic_id)).json()

        await _archive_cluster(
            db_pool, await _cluster_by_label(db_pool, topic_id, "Youth Grievance: cjp")
        )
        await _archive_cluster(
            db_pool,
            await _cluster_by_label(db_pool, topic_id, "Protests against education policy reforms"),
        )
        await _add_bound_cluster(db_pool, topic_id, "Hostel fee strike", sources[0:2])
        await _add_bound_cluster(db_pool, topic_id, "Exam boycott pledges", sources[2:4])
        model.answer("Hostel fee strike and exam boycott")
        await _bind_and_name(db_pool, topic_id)

        (renamed,) = (await _list(client, topic_id)).json()
        assert renamed["id"] == named["id"]
        assert renamed["name"] == "Hostel fee strike and exam boycott"
        assert renamed["named_at"] > named["named_at"]
        assert len(renamed["former_names"]) == 1
        former = renamed["former_names"][0]
        assert former["name"] == "Campus reading circles harden into a dated public call"
        assert former["named_at"] == named["named_at"]
        assert former["superseded_at"] == renamed["named_at"]

    async def test_the_turnover_fraction_comes_from_settings(
        self, db_pool, client, youth_grievance, model, sources, monkeypatch
    ):
        """At 0.2, the single joining cluster that 0.5 tolerates renames."""
        from anveshak.analyst.settings import settings

        monkeypatch.setattr(settings, "situation_rename_turnover_fraction", 0.2)
        topic_id = youth_grievance["topic_id"]
        model.answer("Campus reading circles harden into a dated public call")
        await _bind_and_name(db_pool, topic_id)

        await _add_bound_cluster(db_pool, topic_id, "Fourth cluster", sources[0:2])
        model.answer("Campus protest network widens")
        await _bind_and_name(db_pool, topic_id)

        (situation,) = (await _list(client, topic_id)).json()
        assert situation["name"] == "Campus protest network widens"
        assert [f["name"] for f in situation["former_names"]] == [
            "Campus reading circles harden into a dated public call"
        ]

    async def test_former_names_are_listed_most_recent_first(
        self, db_pool, client, youth_grievance, model, sources, monkeypatch
    ):
        from anveshak.analyst.settings import settings

        monkeypatch.setattr(settings, "situation_rename_turnover_fraction", 0.2)
        topic_id = youth_grievance["topic_id"]
        model.answer("First name")
        await _bind_and_name(db_pool, topic_id)
        await _add_bound_cluster(db_pool, topic_id, "Fourth cluster", sources[0:2])
        model.answer("Second name")
        await _bind_and_name(db_pool, topic_id)
        await _add_bound_cluster(db_pool, topic_id, "Fifth cluster", sources[2:4])
        await _add_bound_cluster(db_pool, topic_id, "Sixth cluster", sources[4:6])
        model.answer("Third name")
        await _bind_and_name(db_pool, topic_id)

        (situation,) = (await _list(client, topic_id)).json()
        assert situation["name"] == "Third name"
        assert [f["name"] for f in situation["former_names"]] == ["Second name", "First name"]

    async def test_an_analyst_can_ask_for_a_new_name(self, db_pool, client, youth_grievance, model):
        """Analyst action renames without any turnover, through the worker."""
        topic_id = youth_grievance["topic_id"]
        model.answer("Campus reading circles harden into a dated public call")
        await _bind_and_name(db_pool, topic_id)
        (situation,) = (await _list(client, topic_id)).json()

        queue = RecordingQueue()
        app.state.arq_pool = queue
        try:
            response = await client.post(
                f"/api/v1/topics/{topic_id}/situations/{situation['id']}/rename",
                headers=_auth(TEST_ORG_ID),
            )
        finally:
            del app.state.arq_pool

        assert response.status_code == 202
        assert len(model.prompts) == 1, "the route must not call the model itself"
        model.answer("Student union demands named date")
        await queue.drain(db_pool)

        (renamed,) = (await _list(client, topic_id)).json()
        assert renamed["name"] == "Student union demands named date"
        assert [f["name"] for f in renamed["former_names"]] == [
            "Campus reading circles harden into a dated public call"
        ]

    async def test_another_organisation_cannot_ask_for_a_new_name(
        self, db_pool, client, youth_grievance, model, other_org
    ):
        topic_id = youth_grievance["topic_id"]
        model.answer("Campus reading circles harden into a dated public call")
        await _bind_and_name(db_pool, topic_id)
        (situation,) = (await _list(client, topic_id)).json()

        queue = RecordingQueue()
        app.state.arq_pool = queue
        try:
            response = await client.post(
                f"/api/v1/topics/{topic_id}/situations/{situation['id']}/rename",
                headers=_auth(other_org),
            )
        finally:
            del app.state.arq_pool

        assert response.status_code == 404
        assert queue.jobs == []

    async def test_a_situation_from_another_topic_cannot_be_renamed_through_this_one(
        self, db_pool, client, youth_grievance, model, make_topic
    ):
        topic_id = youth_grievance["topic_id"]
        model.answer("Campus reading circles harden into a dated public call")
        await _bind_and_name(db_pool, topic_id)
        (situation,) = (await _list(client, topic_id)).json()
        elsewhere = await make_topic(name="Integration Test Topic situation elsewhere")

        queue = RecordingQueue()
        app.state.arq_pool = queue
        try:
            response = await client.post(
                f"/api/v1/topics/{elsewhere}/situations/{situation['id']}/rename",
                headers=_auth(TEST_ORG_ID),
            )
        finally:
            del app.state.arq_pool

        assert response.status_code == 404
        assert queue.jobs == []

    async def test_the_named_response_is_written_for_the_frontend_test(
        self, db_pool, client, youth_grievance, model, sources, monkeypatch
    ):
        """A named Situation with a former name, as the route really returns it."""
        from anveshak.analyst.settings import settings

        monkeypatch.setattr(settings, "situation_rename_turnover_fraction", 0.2)
        topic_id = youth_grievance["topic_id"]
        model.answer("Campus reading circles converge on a shared fund")
        await _bind_and_name(db_pool, topic_id)
        await _add_bound_cluster(db_pool, topic_id, "Fourth cluster", sources[0:2])
        model.answer("Campus reading circles harden into a dated public call")
        await _bind_and_name(db_pool, topic_id)
        situations = (await _list(client, topic_id)).json()

        for i, situation in enumerate(situations, start=1):
            situation["id"] = f"situation-{i}"
            situation["topic_id"] = "topic-youth-grievance"
            situation["labels"]["topic_id"] = "topic-youth-grievance"
            situation["created_at"] = "2026-07-30T09:00:00Z"
            situation["named_at"] = "2026-08-02T09:00:00Z"
            for former in situation["former_names"]:
                former["named_at"] = "2026-07-30T09:00:00Z"
                former["superseded_at"] = "2026-08-02T09:00:00Z"
            for j, narrative in enumerate(situation["narratives"], start=1):
                narrative["id"] = f"narrative-{i}-{j}"

        NAMED_FRONTEND_FIXTURE.write_text(json.dumps(situations, indent=2, sort_keys=True) + "\n")


class TestNamingFailure:
    @pytest.mark.parametrize(
        "reply",
        [
            "I think this story is about students.",
            json.dumps({"title": "Wrong key"}),
            json.dumps({"name": ""}),
            json.dumps({"name": "x" * 400}),
            json.dumps({"name": "Line one\nline two"}),
        ],
        ids=["prose", "wrong-key", "empty", "too-long", "multi-line"],
    )
    async def test_an_invalid_response_leaves_the_situation_unnamed_and_warns(
        self, db_pool, client, youth_grievance, model, naming_logs, reply
    ):
        model.replies.append(reply)

        await _bind_and_name(db_pool, youth_grievance["topic_id"])

        (situation,) = (await _list(client, youth_grievance["topic_id"])).json()
        assert situation["name"] is None
        assert situation["named_at"] is None
        warnings = [e for e in naming_logs if e["log_level"] == "warning"]
        assert [e["event"] for e in warnings] == ["situations.name.invalid_response"]
        assert warnings[0]["situation_id"] == situation["id"]

    async def test_a_failed_call_leaves_the_situation_unnamed_and_warns(
        self, db_pool, client, youth_grievance, model, naming_logs
    ):
        model.replies.append(httpx.ConnectError("ollama unreachable"))

        await _bind_and_name(db_pool, youth_grievance["topic_id"])

        (situation,) = (await _list(client, youth_grievance["topic_id"])).json()
        assert situation["name"] is None
        warnings = [e for e in naming_logs if e["log_level"] == "warning"]
        assert [e["event"] for e in warnings] == ["situations.name.call_failed"]
        assert warnings[0]["situation_id"] == situation["id"]

    async def test_a_refused_cloud_provider_leaves_the_situation_unnamed_and_warns(
        self, db_pool, client, youth_grievance, model, naming_logs
    ):
        from anveshak.llm import CloudProviderRefusedError

        model.replies.append(CloudProviderRefusedError("cloud refused in production"))

        await _bind_and_name(db_pool, youth_grievance["topic_id"])

        (situation,) = (await _list(client, youth_grievance["topic_id"])).json()
        assert situation["name"] is None
        assert [e["event"] for e in naming_logs if e["log_level"] == "warning"] == [
            "situations.name.call_failed"
        ]

    async def test_an_unnamed_situation_is_tried_again_on_the_next_pass(
        self, db_pool, client, youth_grievance, model
    ):
        model.replies.append("not json")
        await _bind_and_name(db_pool, youth_grievance["topic_id"])

        model.answer("Campus reading circles harden into a dated public call")
        await _bind_and_name(db_pool, youth_grievance["topic_id"])

        (situation,) = (await _list(client, youth_grievance["topic_id"])).json()
        assert situation["name"] == "Campus reading circles harden into a dated public call"
        assert situation["former_names"] == []

    async def test_a_failed_rename_keeps_the_current_name(
        self, db_pool, client, youth_grievance, model, sources, monkeypatch
    ):
        from anveshak.analyst.settings import settings

        monkeypatch.setattr(settings, "situation_rename_turnover_fraction", 0.2)
        topic_id = youth_grievance["topic_id"]
        model.answer("Campus reading circles harden into a dated public call")
        await _bind_and_name(db_pool, topic_id)

        await _add_bound_cluster(db_pool, topic_id, "Fourth cluster", sources[0:2])
        model.replies.append("not json")
        await _bind_and_name(db_pool, topic_id)

        (situation,) = (await _list(client, topic_id)).json()
        assert situation["name"] == "Campus reading circles harden into a dated public call"
        assert situation["former_names"] == []
