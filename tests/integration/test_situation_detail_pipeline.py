"""A Situation's dated arc, from seeded signals to the detail route - issue #63.

Seam 1 of the Situation spec, for the detail page: seed a real database with
dated content, the Narrative Clusters it fell into, the identifiers extracted
from it and the signals detection fired; run the binding job; then ask the API
for the Situation's arc and for the evidence behind one entry.

Every date an analyst reads is a Publication Time. The Youth Grievance arc
ended on 2026-07-30, yet a clustering run under the real clock re-fired
convergence on the same items on 2026-09-16. Dated by signal creation time,
that run reads as a September resurgence that never happened. Placed at the
latest Publication Time among its evidence, it lands back inside the arc.

After asserting, both responses are written to committed fixtures that the
frontend component test renders, so a renamed field fails the frontend suite
rather than leaving it green against a payload the server no longer produces.

Requires: Docker Compose (PostgreSQL). Run: make test-integration
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, AsyncIterator

import asyncpg
import httpx
import pytest
import structlog.testing
from anveshak.api.auth.jwt import create_access_token
from anveshak.api.db.pool import _init_connection, get_db
from anveshak.api.main import app
from anveshak.db import DBConnection

from tests.conftest import POSTGRES_URL, TEST_ORG_ID

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

LABELS_JSON = '{"classification":"OPEN","domain":"osint","owner_org":"anveshak"}'
OTHER_ORG_ID = "org-situation-detail-other"

FIXTURES = Path(__file__).resolve().parents[2] / "frontend" / "src" / "test" / "fixtures"
DETAIL_FIXTURE = FIXTURES / "situation_detail.json"
NO_CALL_DETAIL_FIXTURE = FIXTURES / "situation_detail_no_call.json"
SIGNALLED_LIST_FIXTURE = FIXTURES / "situations_signalled.json"
EVIDENCE_FIXTURE = FIXTURES / "situation_evidence.json"
CASE_FIXTURE = FIXTURES / "case_from_situation.json"
CASE_SIGNALS_FIXTURE = FIXTURES / "case_from_situation_signals.json"


def _at(month: int, day: int) -> datetime:
    return datetime(2026, month, day, 9, 0, tzinfo=UTC)


def _days_ago(days: int) -> datetime:
    """Relative to the wall clock, which is the Reference Time a read uses."""
    return datetime.now(UTC) - timedelta(days=days)


# ---------------------------------------------------------------------------
# Seeding
# ---------------------------------------------------------------------------


async def _add_items(
    conn: DBConnection,
    topic_id: str,
    cluster_id: str | None,
    *,
    source_ids: list[str],
    published_at: datetime | None,
    content_quality: str = "good",
    org_id: str = TEST_ORG_ID,
) -> list[str]:
    """One item per source, all published at the same moment, or undated."""
    item_ids = []
    for source_id in source_ids:
        item_id = str(uuid.uuid4())
        text = f"situation detail item {item_id}"
        await conn.execute(
            """
            INSERT INTO content_items (
                id, topic_id, source_id, narrative_cluster_id, org_id,
                raw_text, clean_text, content_hash, url, title, captured_at,
                published_at, labels, content_quality, quality_gate, quality_ruleset
            )
            VALUES ($1, $2, $3, $4, $5, $6, $6, $7, $8, $9, NOW(), $10, $11::jsonb, $12, 'fixture', 'test:fixture')
            """,
            item_id,
            topic_id,
            source_id,
            cluster_id,
            org_id,
            text,
            hashlib.sha256(text.encode()).hexdigest(),
            f"https://example.com/{item_id[:8]}",
            f"Post {item_id[:8]}",
            published_at,
            LABELS_JSON,
            content_quality,
        )
        item_ids.append(item_id)
    return item_ids


async def _add_cluster(conn: DBConnection, topic_id: str, label: str) -> str:
    cluster_id = str(uuid.uuid4())
    await conn.execute(
        """
        INSERT INTO narrative_clusters (
            id, topic_id, label, item_count, independent_source_count,
            created_at, updated_at, labels
        )
        VALUES ($1, $2, $3, 0, 0, NOW(), NOW(), $4::jsonb)
        """,
        cluster_id,
        topic_id,
        label,
        LABELS_JSON,
    )
    return cluster_id


async def _add_identifiers(
    conn: DBConnection, item_id: str, identifiers: list[tuple[str, str]]
) -> None:
    for entity_type, entity_text in identifiers:
        await conn.execute(
            """
            INSERT INTO extracted_entities (id, content_item_id, entity_type, entity_text, labels)
            VALUES ($1, $2, $3, $4, $5::jsonb)
            """,
            str(uuid.uuid4()),
            item_id,
            entity_type,
            entity_text,
            LABELS_JSON,
        )


async def _add_signal(
    conn: DBConnection,
    topic_id: str,
    cluster_id: str | None,
    signal_type: str,
    *,
    created_at: datetime,
    evidence: dict[str, Any],
    description: str,
) -> str:
    """A signal row as detection writes it: stamped with the pass's Reference Time."""
    signal_id = str(uuid.uuid4())
    await conn.execute(
        """
        INSERT INTO signals (
            id, topic_id, cluster_id, signal_type, description, evidence,
            status, created_at, updated_at, labels
        )
        VALUES ($1, $2, $3, $4, $5, $6::jsonb, 'new', $7, $7, $8::jsonb)
        """,
        signal_id,
        topic_id,
        cluster_id,
        signal_type,
        description,
        json.dumps(evidence),
        created_at,
        LABELS_JSON,
    )
    return signal_id


@pytest.fixture
async def sources(make_source) -> list[str]:
    return [
        await make_source(name=f"Test Source situation detail {i:02d}", credibility_score=40.0 + i)
        for i in range(12)
    ]


@pytest.fixture
async def youth_grievance(db_pool, make_topic, sources) -> dict[str, Any]:
    """The recorded arc: convergence in May, spread in June, a public call in July.

    Each signal is stamped with the Replay stage it fired in, a few days after
    the content it counted. The September signals are the real-clock run that
    re-fired on the same items. Two items carry no Publication Time.
    """
    topic_id = await make_topic(name="Integration Test Topic situation detail")
    async with db_pool.acquire() as conn:
        circles = await _add_cluster(conn, topic_id, "Youth Grievance: cjp")
        spread = await _add_cluster(conn, topic_id, "Student Grievance Movement Expansion")
        call = await _add_cluster(conn, topic_id, "Protests against education policy reforms")

        may_19 = await _add_items(
            conn, topic_id, circles, source_ids=sources[0:3], published_at=_at(5, 19)
        )
        await _add_items(conn, topic_id, circles, source_ids=sources[3:5], published_at=_at(5, 26))
        june = await _add_items(
            conn, topic_id, spread, source_ids=sources[3:7], published_at=_at(6, 14)
        )
        await _add_items(conn, topic_id, spread, source_ids=sources[7:9], published_at=_at(6, 21))
        await _add_items(conn, topic_id, spread, source_ids=sources[9:10], published_at=None)
        stating = await _add_items(
            conn, topic_id, call, source_ids=sources[8:11], published_at=_at(7, 10)
        )
        await _add_items(conn, topic_id, call, source_ids=sources[11:12], published_at=_at(7, 30))
        undated_call = await _add_items(
            conn, topic_id, call, source_ids=sources[0:1], published_at=None
        )
        # Too poor to cluster, so too poor to stand as evidence.
        await _add_items(
            conn,
            topic_id,
            call,
            source_ids=sources[1:2],
            published_at=_at(8, 2),
            content_quality="low_quality",
        )

        await _add_identifiers(
            conn, may_19[0], [("UPI", "cjpfund@okaxis"), ("URL_DOMAIN", "thehindu.com")]
        )
        await _add_identifiers(
            conn,
            june[0],
            [
                ("UPI", "cjpfund@okaxis"),
                ("TELEGRAM_HANDLE", "@CJP_Official_Updates"),
                ("PHONE_IN", "+919876543210"),
                ("URL_DOMAIN", "thehindu.com"),
                ("PERSON", "Ravi Kumar"),
            ],
        )
        await _add_identifiers(
            conn,
            stating[0],
            [
                ("TELEGRAM_HANDLE", "@cjp_official_updates"),
                ("PHONE_IN", "+919876543210"),
                ("URL_DOMAIN", "thehindu.com"),
                ("PERSON", "Ravi Kumar"),
            ],
        )

        def convergence(isc: int) -> dict[str, Any]:
            return {"independent_source_count": isc}

        signals = {
            "circles_may": await _add_signal(
                conn,
                topic_id,
                circles,
                "multi_source_convergence",
                created_at=_at(5, 22),
                evidence=convergence(3),
                description="3 independent sources carrying one narrative",
            ),
            "circles_june": await _add_signal(
                conn,
                topic_id,
                circles,
                "multi_source_convergence",
                created_at=_at(6, 1),
                evidence=convergence(5),
                description="5 independent sources carrying one narrative",
            ),
            "spread": await _add_signal(
                conn,
                topic_id,
                spread,
                "multi_source_convergence",
                created_at=_at(6, 24),
                evidence=convergence(6),
                description="6 independent sources carrying one narrative",
            ),
            "call": await _add_signal(
                conn,
                topic_id,
                call,
                "mobilization_call",
                created_at=_at(7, 12),
                evidence={
                    "cluster_id": call,
                    "content_item_ids": [stating[0], stating[1], undated_call[0]],
                    "extracted_date": "2026-07-20",
                },
                description="A public call names 2026-07-20",
            ),
            "call_converges": await _add_signal(
                conn,
                topic_id,
                call,
                "multi_source_convergence",
                created_at=_at(7, 31),
                evidence=convergence(4),
                description="4 independent sources carrying one narrative",
            ),
        }
        # The real-clock run, re-firing on items published months earlier.
        for name, cluster_id in (("circles", circles), ("spread", spread), ("call", call)):
            signals[f"phantom_{name}"] = await _add_signal(
                conn,
                topic_id,
                cluster_id,
                "multi_source_convergence",
                created_at=_at(9, 16),
                evidence=convergence(10),
                description="10 independent sources carrying one narrative",
            )
        # Fired by the identifier engine on no cluster, so it belongs to no Situation.
        await _add_signal(
            conn,
            topic_id,
            None,
            "identifier_convergence",
            created_at=_at(9, 16),
            evidence={"identifier_type": "UPI"},
            description="One UPI ID across 3 sources",
        )
    return {
        "topic_id": topic_id,
        "clusters": {"circles": circles, "spread": spread, "call": call},
        "signals": signals,
        "items": {"stating": stating, "undated_call": undated_call[0]},
        "sources": sources,
    }


@pytest.fixture
async def other_org(db_pool) -> AsyncIterator[str]:
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO organizations (id, name, slug, is_active, created_at, "
            "updated_at, labels) VALUES ($1, $1, $1, true, NOW(), NOW(), $2::jsonb) "
            "ON CONFLICT (id) DO NOTHING",
            OTHER_ORG_ID,
            LABELS_JSON,
        )
    yield OTHER_ORG_ID
    async with db_pool.acquire() as conn:
        await conn.execute("DELETE FROM organizations WHERE id = $1", OTHER_ORG_ID)


@pytest.fixture
async def api_pool() -> AsyncIterator[asyncpg.Pool]:
    """A pool opened as the API opens its own, with the jsonb codec registered.

    The routes write as well as read, and a write that is correct on a bare
    pool can store a JSON string instead of an object on the API's.
    """
    pool = await asyncpg.create_pool(POSTGRES_URL, min_size=1, max_size=3, init=_init_connection)
    yield pool
    await pool.close()


@pytest.fixture
async def client(api_pool: asyncpg.Pool) -> AsyncIterator[httpx.AsyncClient]:
    """The real application against the test database, lifespan not run."""

    async def _override_get_db() -> AsyncIterator[DBConnection]:
        async with api_pool.acquire() as conn:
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


async def _bind_one(db_pool: asyncpg.Pool, topic_id: str) -> str:
    """Run the binding job and return the Topic's one Situation."""
    from anveshak.analyst.jobs import bind_situations_job

    class _Queue:
        async def enqueue_job(self, *args: Any, **kwargs: Any) -> None:
            pass

    await bind_situations_job({"db_pool": db_pool, "redis": _Queue()}, topic_id)
    async with db_pool.acquire() as conn:
        rows = await conn.fetch("SELECT id FROM situations WHERE topic_id = $1", topic_id)
    assert len(rows) == 1, "the Topic's clusters should bind into one Situation"
    return rows[0]["id"]


@pytest.fixture
async def situation_id(db_pool, youth_grievance) -> str:
    return await _bind_one(db_pool, youth_grievance["topic_id"])


@pytest.fixture
def lone_cluster(db_pool, make_topic, sources):
    """A Topic with one Narrative Cluster, its items published on the given dates.

    Returns the Topic, the cluster and the item ids by date, for a test to
    add the signals it needs before binding.
    """

    async def _seed(
        name: str, published: list[datetime]
    ) -> tuple[str, str, dict[datetime, list[str]]]:
        topic_id = await make_topic(name=f"Integration Test Topic situation phase {name}")
        async with db_pool.acquire() as conn:
            cluster_id = await _add_cluster(conn, topic_id, name)
            items = {
                when: await _add_items(
                    conn, topic_id, cluster_id, source_ids=sources[0:3], published_at=when
                )
                for when in published
            }
        return topic_id, cluster_id, items

    return _seed


def _convergence(isc: int = 3) -> dict[str, Any]:
    return {"independent_source_count": isc}


@pytest.fixture
async def no_call_situation(db_pool, lone_cluster) -> dict[str, Any]:
    """Convergence and no mobilisation call, on fixed dates so its fixture is stable."""
    published = _at(5, 19)
    topic_id, cluster_id, _ = await lone_cluster("no call", [published])
    async with db_pool.acquire() as conn:
        signal_id = await _add_signal(
            conn,
            topic_id,
            cluster_id,
            "multi_source_convergence",
            created_at=_at(5, 22),
            evidence=_convergence(),
            description="3 independent sources carrying one narrative",
        )
    return {
        "topic_id": topic_id,
        "cluster_id": cluster_id,
        "signal_id": signal_id,
        "situation_id": await _bind_one(db_pool, topic_id),
    }


async def _detail(
    client: httpx.AsyncClient, topic_id: str, situation_id: str, org_id: str = TEST_ORG_ID
) -> httpx.Response:
    return await client.get(
        f"/api/v1/topics/{topic_id}/situations/{situation_id}", headers=_auth(org_id)
    )


async def _evidence(
    client: httpx.AsyncClient,
    topic_id: str,
    situation_id: str,
    signal_id: str,
    org_id: str = TEST_ORG_ID,
) -> httpx.Response:
    return await client.get(
        f"/api/v1/topics/{topic_id}/situations/{situation_id}/timeline/{signal_id}/evidence",
        headers=_auth(org_id),
    )


def _day(iso: str) -> str:
    return iso[:10]


# ---------------------------------------------------------------------------
# The timeline
# ---------------------------------------------------------------------------


class TestTimelineIsOnPublicationTime:
    async def test_the_timeline_spans_the_arc_with_no_september_entry(
        self, client, youth_grievance, situation_id
    ):
        response = await _detail(client, youth_grievance["topic_id"], situation_id)

        assert response.status_code == 200
        days = [_day(e["published_at"]) for e in response.json()["timeline"]]
        assert days[0] == "2026-05-19"
        assert days[-1] == "2026-07-30"
        assert not [d for d in days if d.startswith("2026-09")]

    async def test_entries_are_in_date_order(self, client, youth_grievance, situation_id):
        timeline = (await _detail(client, youth_grievance["topic_id"], situation_id)).json()[
            "timeline"
        ]

        dates = [e["published_at"] for e in timeline]
        assert dates == sorted(dates)

    async def test_a_signal_sits_at_the_latest_publication_among_its_evidence(
        self, client, youth_grievance, situation_id
    ):
        """Convergence counted on 2026-06-01 had seen the May 19 and May 26 items."""
        timeline = (await _detail(client, youth_grievance["topic_id"], situation_id)).json()[
            "timeline"
        ]
        by_signal = {e["signal_id"]: e for e in timeline}
        signals = youth_grievance["signals"]

        assert _day(by_signal[signals["circles_may"]]["published_at"]) == "2026-05-19"
        june = by_signal[signals["circles_june"]]
        assert _day(june["earliest_published_at"]) == "2026-05-19"
        assert _day(june["published_at"]) == "2026-05-26"
        assert june["evidence_item_count"] == 5

    async def test_the_september_run_lands_on_the_dates_its_items_were_published(
        self, client, youth_grievance, situation_id
    ):
        timeline = (await _detail(client, youth_grievance["topic_id"], situation_id)).json()[
            "timeline"
        ]
        by_signal = {e["signal_id"]: e for e in timeline}
        signals = youth_grievance["signals"]

        assert _day(by_signal[signals["phantom_circles"]]["published_at"]) == "2026-05-26"
        assert _day(by_signal[signals["phantom_spread"]]["published_at"]) == "2026-06-21"
        assert _day(by_signal[signals["phantom_call"]]["published_at"]) == "2026-07-30"

    async def test_each_entry_names_the_signal_type_that_produced_it(
        self, client, youth_grievance, situation_id
    ):
        timeline = (await _detail(client, youth_grievance["topic_id"], situation_id)).json()[
            "timeline"
        ]
        by_signal = {e["signal_id"]: e for e in timeline}

        assert by_signal[youth_grievance["signals"]["call"]]["signal_type"] == "mobilization_call"
        assert by_signal[youth_grievance["signals"]["spread"]]["signal_type"] == (
            "multi_source_convergence"
        )

    async def test_a_signal_on_no_member_cluster_is_not_on_the_timeline(
        self, client, youth_grievance, situation_id
    ):
        timeline = (await _detail(client, youth_grievance["topic_id"], situation_id)).json()[
            "timeline"
        ]

        assert {e["signal_type"] for e in timeline} == {
            "multi_source_convergence",
            "mobilization_call",
        }
        assert len(timeline) == len(youth_grievance["signals"])

    async def test_items_lacking_a_publication_time_are_a_footnote_count(
        self, client, youth_grievance, situation_id
    ):
        detail = (await _detail(client, youth_grievance["topic_id"], situation_id)).json()

        assert detail["undated_item_count"] == 2
        assert detail["undated_signal_count"] == 0

    async def test_a_signal_with_only_undated_evidence_is_counted_not_dated(
        self, db_pool, client, youth_grievance, situation_id
    ):
        async with db_pool.acquire() as conn:
            await _add_signal(
                conn,
                youth_grievance["topic_id"],
                youth_grievance["clusters"]["call"],
                "mobilization_call",
                created_at=_at(9, 16),
                evidence={"content_item_ids": [youth_grievance["items"]["undated_call"]]},
                description="A public call with no date of its own",
            )

        detail = (await _detail(client, youth_grievance["topic_id"], situation_id)).json()

        assert detail["undated_signal_count"] == 1
        assert len(detail["timeline"]) == len(youth_grievance["signals"])

    async def test_undated_evidence_outside_the_member_clusters_is_counted(
        self, db_pool, client, make_topic, sources, youth_grievance, situation_id
    ):
        """A signal can name an item that clustering left out of the cluster."""
        topic_id = youth_grievance["topic_id"]
        async with db_pool.acquire() as conn:
            unclustered = await _add_items(
                conn, topic_id, None, source_ids=sources[2:3], published_at=None
            )
            await _add_signal(
                conn,
                topic_id,
                youth_grievance["clusters"]["call"],
                "mobilization_call",
                created_at=_at(7, 14),
                evidence={
                    "content_item_ids": [youth_grievance["items"]["stating"][2], unclustered[0]]
                },
                description="A public call repeated",
            )

        detail = (await _detail(client, topic_id, situation_id)).json()

        assert detail["undated_item_count"] == 3

    async def test_the_detail_carries_the_listed_figures_and_labels(
        self, client, youth_grievance, situation_id
    ):
        detail = (await _detail(client, youth_grievance["topic_id"], situation_id)).json()

        assert detail["id"] == situation_id
        assert detail["cluster_count"] == 3
        assert detail["independent_source_count"] == 12
        assert {n["id"] for n in detail["narratives"]} == set(youth_grievance["clusters"].values())
        assert detail["labels"]["classification"] == "OPEN"
        assert detail["labels"]["topic_id"] == youth_grievance["topic_id"]


# ---------------------------------------------------------------------------
# Binding identifiers
# ---------------------------------------------------------------------------


class TestBindingIdentifiers:
    async def test_the_identifiers_shared_across_member_clusters_are_one_set(
        self, client, youth_grievance, situation_id
    ):
        detail = (await _detail(client, youth_grievance["topic_id"], situation_id)).json()

        shown = {
            (i["entity_type"], i["entity_text"].lower(), i["cluster_count"])
            for i in detail["binding_identifiers"]
        }
        assert shown == {
            ("UPI", "cjpfund@okaxis", 2),
            ("TELEGRAM_HANDLE", "@cjp_official_updates", 2),
            ("PHONE_IN", "+919876543210", 2),
            ("URL_DOMAIN", "thehindu.com", 3),
        }

    async def test_a_news_domain_is_shown_but_not_as_binding_on_its_own(
        self, client, youth_grievance, situation_id
    ):
        """Every cluster cites the same news sites; that is not FIR material."""
        identifiers = (await _detail(client, youth_grievance["topic_id"], situation_id)).json()[
            "binding_identifiers"
        ]

        alone = {i["entity_type"]: i["binds_alone"] for i in identifiers}
        assert alone == {
            "UPI": True,
            "TELEGRAM_HANDLE": True,
            "PHONE_IN": True,
            "URL_DOMAIN": False,
        }
        assert identifiers[-1]["entity_type"] == "URL_DOMAIN"

    async def test_identifier_detail_fails_open_with_a_log(
        self, client, youth_grievance, situation_id, monkeypatch
    ):
        from anveshak.api.db import situations as situations_db

        async def _broken(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
            raise asyncpg.PostgresError("identifier lookup failed")

        monkeypatch.setattr(situations_db, "list_binding_identifiers", _broken)

        with structlog.testing.capture_logs() as logs:
            response = await _detail(client, youth_grievance["topic_id"], situation_id)

        assert response.status_code == 200
        detail = response.json()
        assert detail["binding_identifiers"] is None
        assert len(detail["timeline"]) == len(youth_grievance["signals"])
        assert any(
            entry["event"] == "situations.detail.enrichment_failed"
            and entry["step"] == "binding_identifiers"
            and entry["log_level"] == "warning"
            for entry in logs
        )


# ---------------------------------------------------------------------------
# Situation Phase - issue #64
# ---------------------------------------------------------------------------


class TestSituationPhase:
    async def test_the_youth_grievance_arc_resolves_to_quiet(
        self, client, youth_grievance, situation_id
    ):
        """The arc ended on 2026-07-30; the September re-fire is not new activity."""
        detail = (await _detail(client, youth_grievance["topic_id"], situation_id)).json()

        assert detail["phase"] == "quiet"

    async def test_a_call_stating_a_date_still_ahead_is_mobilising(
        self, db_pool, client, lone_cluster
    ):
        """The content went silent weeks ago, but the date it named has not come."""
        published = _days_ago(60)
        topic_id, cluster_id, items = await lone_cluster("future call", [published])
        async with db_pool.acquire() as conn:
            await _add_signal(
                conn,
                topic_id,
                cluster_id,
                "mobilization_call",
                created_at=_days_ago(58),
                evidence={
                    "content_item_ids": items[published],
                    "extracted_date": (datetime.now(UTC) + timedelta(days=10)).date().isoformat(),
                },
                description="A public call names a date ten days from now",
            )
        situation_id = await _bind_one(db_pool, topic_id)

        detail = (await _detail(client, topic_id, situation_id)).json()

        assert detail["phase"] == "mobilising"

    async def test_a_call_published_inside_the_quiet_window_is_mobilising(
        self, db_pool, client, lone_cluster
    ):
        """The date it named has passed, but the call itself is recent."""
        published = _days_ago(4)
        topic_id, cluster_id, items = await lone_cluster("recent call", [published])
        async with db_pool.acquire() as conn:
            await _add_signal(
                conn,
                topic_id,
                cluster_id,
                "mobilization_call",
                created_at=_days_ago(3),
                evidence={
                    "content_item_ids": items[published],
                    "extracted_date": _days_ago(1).date().isoformat(),
                },
                description="A public call names yesterday",
            )
        situation_id = await _bind_one(db_pool, topic_id)

        detail = (await _detail(client, topic_id, situation_id)).json()

        assert detail["phase"] == "mobilising"

    async def test_recent_convergence_with_no_call_is_forming(self, db_pool, client, lone_cluster):
        topic_id, cluster_id, _ = await lone_cluster("forming", [_days_ago(3)])
        async with db_pool.acquire() as conn:
            await _add_signal(
                conn,
                topic_id,
                cluster_id,
                "multi_source_convergence",
                created_at=_days_ago(2),
                evidence=_convergence(),
                description="3 independent sources carrying one narrative",
            )
        situation_id = await _bind_one(db_pool, topic_id)

        detail = (await _detail(client, topic_id, situation_id)).json()

        assert detail["phase"] == "forming"

    async def test_new_convergence_after_a_quiet_stretch_is_resurgent(
        self, db_pool, client, lone_cluster
    ):
        topic_id, cluster_id, _ = await lone_cluster("resurgent", [_days_ago(90), _days_ago(3)])
        async with db_pool.acquire() as conn:
            for created in (_days_ago(88), _days_ago(1)):
                await _add_signal(
                    conn,
                    topic_id,
                    cluster_id,
                    "multi_source_convergence",
                    created_at=created,
                    evidence=_convergence(),
                    description="3 independent sources carrying one narrative",
                )
        situation_id = await _bind_one(db_pool, topic_id)

        detail = (await _detail(client, topic_id, situation_id)).json()

        assert detail["phase"] == "resurgent"

    async def test_new_content_after_a_quiet_stretch_without_convergence_is_not_resurgent(
        self, db_pool, client, lone_cluster
    ):
        """Resurgence is new convergence, not one more item."""
        topic_id, cluster_id, _ = await lone_cluster("trickle", [_days_ago(90), _days_ago(3)])
        async with db_pool.acquire() as conn:
            await _add_signal(
                conn,
                topic_id,
                cluster_id,
                "multi_source_convergence",
                created_at=_days_ago(88),
                evidence=_convergence(),
                description="3 independent sources carrying one narrative",
            )
        situation_id = await _bind_one(db_pool, topic_id)

        detail = (await _detail(client, topic_id, situation_id)).json()

        assert detail["phase"] == "forming"

    async def test_a_return_long_past_followed_by_steady_activity_is_not_resurgent(
        self, db_pool, client, lone_cluster
    ):
        """The silence that counts is the one directly before the current run.

        Silent from day 200 to day 150, then steady every ten days since: the
        story came back months ago, so new convergence now is forming.
        """
        topic_id, cluster_id, _ = await lone_cluster(
            "steady return", [_days_ago(d) for d in (200, *range(150, 2, -10))]
        )
        async with db_pool.acquire() as conn:
            await _add_signal(
                conn,
                topic_id,
                cluster_id,
                "multi_source_convergence",
                created_at=_days_ago(1),
                evidence=_convergence(),
                description="3 independent sources carrying one narrative",
            )
        situation_id = await _bind_one(db_pool, topic_id)

        detail = (await _detail(client, topic_id, situation_id)).json()

        assert detail["phase"] == "forming"

    async def test_the_quiet_window_comes_from_settings(
        self, client, youth_grievance, situation_id, monkeypatch
    ):
        """Ten years wide, the July call is still inside the quiet window."""
        from anveshak.api.settings import settings

        monkeypatch.setattr(settings, "situation_quiet_window_days", 3650)
        monkeypatch.setattr(settings, "situation_resurgent_window_days", 3650)

        detail = (await _detail(client, youth_grievance["topic_id"], situation_id)).json()

        assert detail["phase"] == "mobilising"

    async def test_the_list_carries_the_phase(self, client, youth_grievance, situation_id):
        situations = (
            await client.get(
                f"/api/v1/topics/{youth_grievance['topic_id']}/situations",
                headers=_auth(TEST_ORG_ID),
            )
        ).json()

        assert [(s["id"], s["phase"]) for s in situations] == [(situation_id, "quiet")]


# ---------------------------------------------------------------------------
# Warning Time and Observed For - issue #64
# ---------------------------------------------------------------------------


class TestWarningTime:
    async def test_warning_time_runs_from_the_first_publication_stating_the_date(
        self, client, youth_grievance, situation_id
    ):
        """The call published 2026-07-10 named 2026-07-20: ten days of warning."""
        warning = (await _detail(client, youth_grievance["topic_id"], situation_id)).json()[
            "warning"
        ]

        assert warning["stated_date"] == "2026-07-20"
        assert _day(warning["first_stated_at"]) == "2026-07-10"
        assert warning["warning_time_days"] == 10

    async def test_observed_for_runs_from_the_earliest_signal_and_is_reported_separately(
        self, client, youth_grievance, situation_id
    ):
        """The earliest signal sits on 2026-05-19, sixty-two days before the date."""
        warning = (await _detail(client, youth_grievance["topic_id"], situation_id)).json()[
            "warning"
        ]

        assert warning["observed_for_days"] == 62
        assert warning["warning_time_days"] != warning["observed_for_days"]

    async def test_a_situation_with_no_mobilisation_call_has_no_warning_time(
        self, client, no_call_situation
    ):
        detail = (
            await _detail(client, no_call_situation["topic_id"], no_call_situation["situation_id"])
        ).json()

        assert detail["warning"] is None

    async def test_a_call_with_no_extracted_date_gives_no_warning_time(
        self, db_pool, client, lone_cluster
    ):
        published = _days_ago(4)
        topic_id, cluster_id, items = await lone_cluster("dateless call", [published])
        async with db_pool.acquire() as conn:
            await _add_signal(
                conn,
                topic_id,
                cluster_id,
                "mobilization_call",
                created_at=_days_ago(3),
                evidence={"content_item_ids": items[published], "extracted_date": None},
                description="A public call that names no date",
            )
        situation_id = await _bind_one(db_pool, topic_id)

        detail = (await _detail(client, topic_id, situation_id)).json()

        assert detail["warning"] is None
        assert detail["phase"] == "mobilising"

    async def test_a_date_stated_after_it_passed_gives_no_warning_time(
        self, db_pool, client, lone_cluster
    ):
        """Content naming a date already gone stated no future date."""
        published = _days_ago(4)
        topic_id, cluster_id, items = await lone_cluster("past date", [published])
        async with db_pool.acquire() as conn:
            await _add_signal(
                conn,
                topic_id,
                cluster_id,
                "mobilization_call",
                created_at=_days_ago(3),
                evidence={
                    "content_item_ids": items[published],
                    "extracted_date": _days_ago(20).date().isoformat(),
                },
                description="A call recalling a date twenty days ago",
            )
        situation_id = await _bind_one(db_pool, topic_id)

        detail = (await _detail(client, topic_id, situation_id)).json()

        assert detail["warning"] is None

    async def test_observed_for_is_absent_when_nothing_was_signalled_before_the_date(
        self, db_pool, client, lone_cluster
    ):
        """First stated 20 days ago for 10 days ago, but only signalled 5 days ago.

        The Warning Time stands; a negative Observed For would be detection
        lag, which is not analyst-facing.
        """
        before, after = _days_ago(20), _days_ago(5)
        topic_id, cluster_id, items = await lone_cluster("late signal", [before, after])
        async with db_pool.acquire() as conn:
            await _add_signal(
                conn,
                topic_id,
                cluster_id,
                "mobilization_call",
                created_at=_days_ago(4),
                evidence={
                    "content_item_ids": [items[before][0], items[after][0]],
                    "extracted_date": _days_ago(10).date().isoformat(),
                },
                description="A public call names a date ten days ago",
            )
        situation_id = await _bind_one(db_pool, topic_id)

        warning = (await _detail(client, topic_id, situation_id)).json()["warning"]

        assert warning["warning_time_days"] == 10
        assert warning["observed_for_days"] is None

    async def test_an_unreadable_stated_date_gives_no_warning_time_and_is_logged(
        self, db_pool, client, lone_cluster
    ):
        published = _days_ago(4)
        topic_id, cluster_id, items = await lone_cluster("unreadable date", [published])
        async with db_pool.acquire() as conn:
            await _add_signal(
                conn,
                topic_id,
                cluster_id,
                "mobilization_call",
                created_at=_days_ago(3),
                evidence={"content_item_ids": items[published], "extracted_date": "next tuesday"},
                description="A public call with a date nobody parsed",
            )
        situation_id = await _bind_one(db_pool, topic_id)

        with structlog.testing.capture_logs() as logs:
            detail = (await _detail(client, topic_id, situation_id)).json()

        assert detail["warning"] is None
        assert any(
            entry["event"] == "situations.phase.unreadable_stated_date"
            and entry["log_level"] == "warning"
            for entry in logs
        )

    async def test_the_latest_stated_date_is_the_one_reported(
        self, db_pool, client, youth_grievance, situation_id
    ):
        """A second call naming a later date is the date still to watch for."""
        async with db_pool.acquire() as conn:
            await _add_signal(
                conn,
                youth_grievance["topic_id"],
                youth_grievance["clusters"]["call"],
                "mobilization_call",
                created_at=_at(7, 31),
                evidence={
                    "content_item_ids": [youth_grievance["items"]["stating"][2]],
                    "extracted_date": "2026-08-15",
                },
                description="A public call names 2026-08-15",
            )

        warning = (await _detail(client, youth_grievance["topic_id"], situation_id)).json()[
            "warning"
        ]

        assert warning["stated_date"] == "2026-08-15"
        assert warning["warning_time_days"] == 36
        assert warning["observed_for_days"] == 88


# ---------------------------------------------------------------------------
# Unacknowledged signals - issue #64
# ---------------------------------------------------------------------------


async def _set_status(db_pool: asyncpg.Pool, signal_id: str, status: str) -> None:
    async with db_pool.acquire() as conn:
        await conn.execute("UPDATE signals SET status = $2 WHERE id = $1", signal_id, status)


class TestUnacknowledgedSignals:
    async def test_every_new_signal_of_the_situation_is_counted(
        self, client, youth_grievance, situation_id
    ):
        """The identifier signal on no cluster belongs to no Situation."""
        detail = (await _detail(client, youth_grievance["topic_id"], situation_id)).json()

        assert detail["unacknowledged_signal_count"] == len(youth_grievance["signals"])

    async def test_acknowledged_and_dismissed_signals_are_not_counted(
        self, db_pool, client, youth_grievance, situation_id
    ):
        signals = youth_grievance["signals"]
        await _set_status(db_pool, signals["circles_may"], "acknowledged")
        await _set_status(db_pool, signals["spread"], "dismissed")

        detail = (await _detail(client, youth_grievance["topic_id"], situation_id)).json()

        assert detail["unacknowledged_signal_count"] == len(signals) - 2

    async def test_the_list_carries_the_count(self, db_pool, client, youth_grievance, situation_id):
        await _set_status(db_pool, youth_grievance["signals"]["call"], "acknowledged")

        situations = (
            await client.get(
                f"/api/v1/topics/{youth_grievance['topic_id']}/situations",
                headers=_auth(TEST_ORG_ID),
            )
        ).json()

        assert situations[0]["unacknowledged_signal_count"] == len(youth_grievance["signals"]) - 1


# ---------------------------------------------------------------------------
# Drill-down
# ---------------------------------------------------------------------------


class TestEvidenceDrillDown:
    async def test_an_entry_shows_its_content_items_with_source_and_credibility(
        self, client, youth_grievance, situation_id
    ):
        signals = youth_grievance["signals"]
        response = await _evidence(
            client, youth_grievance["topic_id"], situation_id, signals["call"]
        )

        assert response.status_code == 200
        evidence = response.json()
        assert evidence["signal_type"] == "mobilization_call"
        items = evidence["items"]
        # Dated first, oldest first, then by source; the undated item last.
        assert [i["id"] for i in items] == [
            *youth_grievance["items"]["stating"][0:2],
            youth_grievance["items"]["undated_call"],
        ]
        assert items[0]["source_name"].startswith("Test Source situation detail")
        assert isinstance(items[0]["source_credibility"], float)
        assert items[-1]["published_at"] is None

    async def test_the_evidence_window_runs_from_earliest_to_latest(
        self, client, youth_grievance, situation_id
    ):
        evidence = (
            await _evidence(
                client,
                youth_grievance["topic_id"],
                situation_id,
                youth_grievance["signals"]["circles_june"],
            )
        ).json()

        assert _day(evidence["earliest_published_at"]) == "2026-05-19"
        assert _day(evidence["published_at"]) == "2026-05-26"
        assert len(evidence["items"]) == 5

    async def test_evidence_counted_by_a_pass_excludes_what_was_published_after_it(
        self, client, youth_grievance, situation_id
    ):
        evidence = (
            await _evidence(
                client,
                youth_grievance["topic_id"],
                situation_id,
                youth_grievance["signals"]["circles_may"],
            )
        ).json()

        assert {_day(i["published_at"]) for i in evidence["items"]} == {"2026-05-19"}

    async def test_low_quality_items_are_not_evidence(self, client, youth_grievance, situation_id):
        evidence = (
            await _evidence(
                client,
                youth_grievance["topic_id"],
                situation_id,
                youth_grievance["signals"]["phantom_call"],
            )
        ).json()

        assert "2026-08-02" not in {_day(i["published_at"]) for i in evidence["items"]}
        assert len(evidence["items"]) == 4

    async def test_a_signal_outside_the_situation_is_not_found(
        self, client, youth_grievance, situation_id
    ):
        response = await _evidence(
            client, youth_grievance["topic_id"], situation_id, str(uuid.uuid4())
        )

        assert response.status_code == 404
        assert response.json() == {"detail": "Timeline entry not found"}


# ---------------------------------------------------------------------------
# Access
# ---------------------------------------------------------------------------


class TestAccess:
    async def test_another_organisation_is_refused_the_situation(
        self, client, youth_grievance, situation_id, other_org
    ):
        response = await _detail(client, youth_grievance["topic_id"], situation_id, other_org)

        assert response.status_code == 404

    async def test_another_organisation_is_refused_the_evidence(
        self, client, youth_grievance, situation_id, other_org
    ):
        response = await _evidence(
            client,
            youth_grievance["topic_id"],
            situation_id,
            youth_grievance["signals"]["call"],
            other_org,
        )

        assert response.status_code == 404

    async def test_a_situation_is_not_found_under_another_topic(
        self, client, make_topic, youth_grievance, situation_id
    ):
        elsewhere = await make_topic(name="Integration Test Topic situation detail elsewhere")

        response = await _detail(client, elsewhere, situation_id)

        assert response.status_code == 404
        assert response.json() == {"detail": "Situation not found"}

    async def test_an_unknown_situation_is_not_found(self, client, youth_grievance, situation_id):
        response = await _detail(client, youth_grievance["topic_id"], str(uuid.uuid4()))

        assert response.status_code == 404
        assert response.json() == {"detail": "Situation not found"}


# ---------------------------------------------------------------------------
# Promotion to a Case - issue #65
# ---------------------------------------------------------------------------

YOUTH_GRIEVANCE_NAME = "Campus reading circles harden into a dated public call"


async def _name(db_pool: asyncpg.Pool, situation_id: str, name: str) -> None:
    """The name the naming job would have stored. The model is not what this tests."""
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE situations SET name = $2, named_at = NOW() WHERE id = $1",
            situation_id,
            name,
        )


async def _promote(
    client: httpx.AsyncClient,
    topic_id: str,
    situation_id: str,
    org_id: str = TEST_ORG_ID,
    *,
    role: str = "analyst",
) -> httpx.Response:
    token = create_access_token(
        subject=f"user-{org_id}", username=f"{role}@{org_id}", role=role, org_id=org_id
    )
    return await client.post(
        f"/api/v1/topics/{topic_id}/situations/{situation_id}/promote",
        json={},
        headers={"Authorization": f"Bearer {token}"},
    )


async def _cases(db_pool: asyncpg.Pool, topic_id: str) -> list[str]:
    async with db_pool.acquire() as conn:
        rows = await conn.fetch("SELECT id FROM trackers WHERE topic_id = $1", topic_id)
    return [r["id"] for r in rows]


def _situation_signals(youth_grievance: dict[str, Any]) -> set[str]:
    """Every signal on the arc's clusters. The identifier signal on no cluster is not one."""
    return set(youth_grievance["signals"].values())


@pytest.fixture
async def named_situation_id(db_pool, situation_id) -> str:
    await _name(db_pool, situation_id, YOUTH_GRIEVANCE_NAME)
    return situation_id


class TestPromotionToCase:
    async def test_promoting_creates_a_case_titled_with_the_situation_name(
        self, client, youth_grievance, named_situation_id
    ):
        response = await _promote(client, youth_grievance["topic_id"], named_situation_id)

        assert response.status_code == 201
        case = response.json()
        assert case["title"] == YOUTH_GRIEVANCE_NAME
        assert case["topic_id"] == youth_grievance["topic_id"]
        assert case["case_number"].startswith("TRK-")
        assert case["status"] == "active"

    async def test_every_signal_of_the_situation_is_linked_to_the_case(
        self, client, youth_grievance, named_situation_id
    ):
        case = (await _promote(client, youth_grievance["topic_id"], named_situation_id)).json()

        response = await client.get(
            f"/api/v1/trackers/{case['id']}/signals", headers=_auth(TEST_ORG_ID)
        )

        assert response.status_code == 200
        linked = response.json()
        assert {s["id"] for s in linked} == _situation_signals(youth_grievance)
        assert {s["linked_by"] for s in linked} == {f"user-{TEST_ORG_ID}"}

    async def test_the_case_counts_its_linked_signals(
        self, client, youth_grievance, named_situation_id
    ):
        case = (await _promote(client, youth_grievance["topic_id"], named_situation_id)).json()

        detail = (
            await client.get(f"/api/v1/trackers/{case['id']}", headers=_auth(TEST_ORG_ID))
        ).json()

        assert detail["signal_count"] == len(_situation_signals(youth_grievance))
        assert detail["note_count"] == 0

    async def test_the_member_content_seeds_the_case(
        self, client, youth_grievance, named_situation_id
    ):
        """Every member item but the low-quality one, dated or not: 5, 7 and 5."""
        case = (await _promote(client, youth_grievance["topic_id"], named_situation_id)).json()

        assert case["content_count"] == 17
        assert case["pending_count"] == 0

    async def test_the_promotion_is_audit_logged_with_the_situation_id(
        self, db_pool, client, youth_grievance, named_situation_id
    ):
        case = (await _promote(client, youth_grievance["topic_id"], named_situation_id)).json()

        async with db_pool.acquire() as conn:
            trail = await conn.fetch(
                "SELECT user_id, action, resource_type, details FROM audit_trail "
                "WHERE resource_id = $1",
                case["id"],
            )
        (entry,) = trail
        assert entry["action"] == "tracker.create_from_situation"
        assert entry["resource_type"] == "tracker"
        assert entry["user_id"] == f"user-{TEST_ORG_ID}"
        details = json.loads(entry["details"])
        assert isinstance(details, dict), "stored as a JSON object, not a JSON string"
        assert details["situation_id"] == named_situation_id
        assert details["signal_count"] == len(_situation_signals(youth_grievance))

        case_log = (
            await client.get(f"/api/v1/trackers/{case['id']}/audit-log", headers=_auth(TEST_ORG_ID))
        ).json()
        promoted = [e for e in case_log if e["action"] == "promoted_from_situation"]
        assert len(promoted) == 1
        assert promoted[0]["detail"]["situation_id"] == named_situation_id
        assert promoted[0]["detail"]["situation_name"] == YOUTH_GRIEVANCE_NAME

    async def test_the_situation_is_unchanged_by_promotion(
        self, db_pool, client, youth_grievance, named_situation_id
    ):
        topic_id = youth_grievance["topic_id"]
        before = (await _detail(client, topic_id, named_situation_id)).json()

        await _promote(client, topic_id, named_situation_id)

        after = (await _detail(client, topic_id, named_situation_id)).json()
        assert after == before
        async with db_pool.acquire() as conn:
            statuses = await conn.fetch(
                "SELECT DISTINCT status FROM signals WHERE topic_id = $1", topic_id
            )
        assert [r["status"] for r in statuses] == ["new"]

    async def test_an_unnamed_situation_is_refused_without_inventing_a_title(
        self, db_pool, client, youth_grievance, situation_id
    ):
        response = await _promote(client, youth_grievance["topic_id"], situation_id)

        assert response.status_code == 409
        assert "not been named" in response.json()["detail"]
        assert await _cases(db_pool, youth_grievance["topic_id"]) == []

    async def test_another_organisation_is_refused(
        self, db_pool, client, youth_grievance, named_situation_id, other_org
    ):
        response = await _promote(
            client, youth_grievance["topic_id"], named_situation_id, other_org
        )

        assert response.status_code == 404
        assert await _cases(db_pool, youth_grievance["topic_id"]) == []

    async def test_a_viewer_cannot_promote(
        self, db_pool, client, youth_grievance, named_situation_id
    ):
        response = await _promote(
            client, youth_grievance["topic_id"], named_situation_id, role="viewer"
        )

        assert response.status_code == 403
        assert await _cases(db_pool, youth_grievance["topic_id"]) == []

    async def test_an_archived_situation_is_not_found(
        self, db_pool, client, youth_grievance, named_situation_id
    ):
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE situations SET archived_at = NOW() WHERE id = $1", named_situation_id
            )

        response = await _promote(client, youth_grievance["topic_id"], named_situation_id)

        assert response.status_code == 404
        assert response.json() == {"detail": "Situation not found"}
        assert await _cases(db_pool, youth_grievance["topic_id"]) == []


# ---------------------------------------------------------------------------
# Frontend fixtures
# ---------------------------------------------------------------------------


class TestFrontendFixtures:
    async def test_the_responses_are_written_for_the_frontend_test(
        self, db_pool, client, youth_grievance, situation_id
    ):
        """The frontend renders the payloads these routes really produce.

        Values that change per run are replaced with stable ones, so the
        committed files only change when the contract does.
        """
        topic_id = youth_grievance["topic_id"]
        # One acknowledged, so the list shows a count that is not every signal.
        await _set_status(db_pool, youth_grievance["signals"]["circles_may"], "acknowledged")
        detail = (await _detail(client, topic_id, situation_id)).json()
        situations = (
            await client.get(f"/api/v1/topics/{topic_id}/situations", headers=_auth(TEST_ORG_ID))
        ).json()
        call = youth_grievance["signals"]["call"]
        evidence = (await _evidence(client, topic_id, situation_id, call)).json()

        ids: dict[str, str] = {situation_id: "situation-1", topic_id: "topic-youth-grievance"}
        for i, narrative in enumerate(detail["narratives"], start=1):
            ids[narrative["id"]] = f"narrative-{i}"
        for i, entry in enumerate(detail["timeline"], start=1):
            ids[entry["signal_id"]] = f"signal-{i}"
        for i, source_id in enumerate(youth_grievance["sources"], start=1):
            ids[source_id] = f"source-{i}"
        for i, item in enumerate(evidence["items"], start=1):
            ids[item["id"]] = f"item-{i}"

        def stable(value: Any) -> Any:
            if isinstance(value, dict):
                return {k: stable(v) for k, v in value.items()}
            if isinstance(value, list):
                return [stable(v) for v in value]
            if isinstance(value, str):
                for real, pinned in ids.items():
                    value = value.replace(real, pinned)
                return value
            return value

        detail = stable(detail)
        detail["created_at"] = "2026-07-30T09:00:00Z"
        situations = stable(situations)
        for situation in situations:
            situation["created_at"] = "2026-07-30T09:00:00Z"
        evidence = stable(evidence)
        for item in evidence["items"]:
            item["url"] = f"https://example.com/{item['id']}"
            item["title"] = f"Post {item['id']}"

        FIXTURES.mkdir(parents=True, exist_ok=True)
        DETAIL_FIXTURE.write_text(json.dumps(detail, indent=2, sort_keys=True) + "\n")
        EVIDENCE_FIXTURE.write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n")
        SIGNALLED_LIST_FIXTURE.write_text(json.dumps(situations, indent=2, sort_keys=True) + "\n")

    async def test_a_situation_with_no_call_is_written_for_the_frontend_test(
        self, client, sources, no_call_situation
    ):
        """The page renders no Warning Time field for this one, not a zero."""
        topic_id = no_call_situation["topic_id"]
        situation_id = no_call_situation["situation_id"]
        detail = (await _detail(client, topic_id, situation_id)).json()
        assert detail["warning"] is None

        ids = {
            situation_id: "situation-no-call",
            topic_id: "topic-no-call",
            no_call_situation["cluster_id"]: "narrative-1",
            no_call_situation["signal_id"]: "signal-1",
        }
        text = json.dumps(detail, indent=2, sort_keys=True)
        for real, pinned in ids.items():
            text = text.replace(real, pinned)
        detail = json.loads(text)
        detail["created_at"] = "2026-05-22T09:00:00Z"

        FIXTURES.mkdir(parents=True, exist_ok=True)
        NO_CALL_DETAIL_FIXTURE.write_text(json.dumps(detail, indent=2, sort_keys=True) + "\n")

    async def test_a_promoted_case_is_written_for_the_frontend_test(
        self, client, youth_grievance, named_situation_id
    ):
        """The Case page renders the signals a promotion really links."""
        topic_id = youth_grievance["topic_id"]
        promoted = (await _promote(client, topic_id, named_situation_id)).json()
        case = (
            await client.get(f"/api/v1/trackers/{promoted['id']}", headers=_auth(TEST_ORG_ID))
        ).json()
        signals = (
            await client.get(
                f"/api/v1/trackers/{promoted['id']}/signals", headers=_auth(TEST_ORG_ID)
            )
        ).json()
        assert len(signals) == len(_situation_signals(youth_grievance))

        ids: dict[str, str] = {
            promoted["id"]: "case-1",
            topic_id: "topic-youth-grievance",
            promoted["case_number"]: "TRK-2026-0001",
        }
        for name, cluster_id in youth_grievance["clusters"].items():
            ids[cluster_id] = f"narrative-{name}"
        for name, signal_id in youth_grievance["signals"].items():
            ids[signal_id] = f"signal-{name.replace('_', '-')}"
        for i, item_id in enumerate(
            [*youth_grievance["items"]["stating"], youth_grievance["items"]["undated_call"]],
            start=1,
        ):
            ids[item_id] = f"item-{i}"
        text = json.dumps({"case": case, "signals": signals}, sort_keys=True)
        for real, pinned in ids.items():
            text = text.replace(real, pinned)
        pinned_payload = json.loads(text)
        case, signals = pinned_payload["case"], pinned_payload["signals"]
        case["topic_name"] = "Youth Grievance"
        for key in ("created_at", "updated_at"):
            case[key] = "2026-10-19T09:00:00Z"
        # Linked in one statement, so every row shares one moment; ordered for a stable file.
        signals.sort(key=lambda s: s["id"])
        for signal in signals:
            signal["linked_at"] = "2026-10-19T09:00:00Z"

        FIXTURES.mkdir(parents=True, exist_ok=True)
        CASE_FIXTURE.write_text(json.dumps(case, indent=2, sort_keys=True) + "\n")
        CASE_SIGNALS_FIXTURE.write_text(json.dumps(signals, indent=2, sort_keys=True) + "\n")
