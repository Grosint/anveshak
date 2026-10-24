"""Who a Case names and what number it carries, read at the API seam - issue #81.

The Cases list showed `a0000000-0000-0000-0000-000000000001` in the Assigned
column, and the Case page showed raw user ids for the assignee, whoever
concluded the Case, note authors and audit actors. Every place a Case names a
person now carries that person's username beside the id, and the id is never
the only thing the client has to show.

Case numbers came in two formats: the capability seed wrote `ANV-2026-0041`
while promotion generated `TRK-2026-0001` from a sequence that knew nothing of
the seeded numbers. The seed now writes the generator's format and advances
`tracker_case_seq` past what it inserted, so the next generated number neither
restarts below the seeded ones nor collides with them.

Requires: Docker Compose (PostgreSQL). Run: make test-integration
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, AsyncIterator

import asyncpg
import httpx
import pytest
from anveshak.api.auth.jwt import create_access_token
from anveshak.api.db.pool import _init_connection, get_db
from anveshak.api.main import app
from anveshak.db import DBConnection

from tests.conftest import LABELS_JSON, POSTGRES_URL, TEST_ORG_ID

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

CAPABILITY_SEED = (
    Path(__file__).resolve().parents[2] / "scripts" / "seed_youth_grievance_capabilities.sql"
)
CASE_NUMBER = re.compile(r"^TRK-\d{4}-(\d{4,})$")


@pytest.fixture
async def api_pool() -> AsyncIterator[asyncpg.Pool]:
    """A pool opened as the API opens its own, with the jsonb codec registered."""
    pool = await asyncpg.create_pool(POSTGRES_URL, min_size=1, max_size=3, init=_init_connection)
    yield pool
    await pool.close()


@pytest.fixture
async def client(api_pool: asyncpg.Pool) -> AsyncIterator[httpx.AsyncClient]:
    async def _override_get_db() -> AsyncIterator[DBConnection]:
        async with api_pool.acquire() as conn:
            yield conn

    app.dependency_overrides[get_db] = _override_get_db
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://seam") as http:
        yield http
    app.dependency_overrides.pop(get_db, None)


@pytest.fixture
async def users(db_pool, ensure_org) -> AsyncIterator[dict[str, dict[str, str]]]:
    """An analyst and an admin of the test org, as real rows in users."""
    accounts = {
        role: {"id": str(uuid.uuid4()), "username": f"{role}-{uuid.uuid4().hex[:8]}@case.test"}
        for role in ("analyst", "admin")
    }
    async with db_pool.acquire() as conn:
        for role, account in accounts.items():
            await conn.execute(
                """
                INSERT INTO users (id, username, password_hash, role, org_id,
                                   created_at, updated_at, labels)
                VALUES ($1, $2, 'not-a-real-hash', $3, $4, NOW(), NOW(), $5::jsonb)
                """,
                account["id"],
                account["username"],
                role,
                TEST_ORG_ID,
                LABELS_JSON,
            )
    yield accounts
    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM users WHERE id = ANY($1::text[])",
            [a["id"] for a in accounts.values()],
        )


def _auth(account: dict[str, str]) -> dict[str, str]:
    token = create_access_token(
        subject=account["id"], username=account["username"], role="analyst", org_id=TEST_ORG_ID
    )
    return {"Authorization": f"Bearer {token}"}


async def _open_case(client: httpx.AsyncClient, topic_id: str, by: dict[str, str]) -> dict:
    response = await client.post(
        "/api/v1/trackers",
        json={"title": "Fund collection channels", "topic_id": topic_id, "status": "active"},
        headers=_auth(by),
    )
    assert response.status_code == 201, response.text
    return response.json()


@pytest.fixture
async def worked_case(client, make_topic, users) -> dict[str, Any]:
    """A Case the admin assigned to the analyst, noted on, and concluded."""
    analyst, admin = users["analyst"], users["admin"]
    topic_id = await make_topic(name="Case identity topic")
    case = await _open_case(client, topic_id, admin)
    for path, body in (
        ("assign", {"assigned_to": analyst["id"]}),
        ("status", {"status": "concluded", "closing_summary": "Referred under the FIR."}),
    ):
        response = await client.patch(
            f"/api/v1/trackers/{case['id']}/{path}", json=body, headers=_auth(admin)
        )
        assert response.status_code == 200, response.text
    response = await client.post(
        f"/api/v1/trackers/{case['id']}/notes",
        json={"body": "One UPI handle across four sources."},
        headers=_auth(analyst),
    )
    assert response.status_code in (200, 201), response.text
    return {"case": case, "topic_id": topic_id, "note": response.json()}


class TestACaseNamesPeopleByUsername:
    async def test_the_list_names_the_assignee(self, client, users, worked_case):
        response = await client.get(
            "/api/v1/trackers",
            params={"topic_id": worked_case["topic_id"]},
            headers=_auth(users["analyst"]),
        )
        (listed,) = response.json()["items"]
        assert listed["assigned_to_name"] == users["analyst"]["username"]

    async def test_the_org_wide_list_names_the_assignee(self, client, users, worked_case):
        response = await client.get(
            "/api/v1/trackers", params={"limit": 100}, headers=_auth(users["analyst"])
        )
        listed = next(t for t in response.json()["items"] if t["id"] == worked_case["case"]["id"])
        assert listed["assigned_to_name"] == users["analyst"]["username"]

    async def test_the_case_names_its_assignee_and_who_concluded_it(
        self, client, users, worked_case
    ):
        case = (
            await client.get(
                f"/api/v1/trackers/{worked_case['case']['id']}", headers=_auth(users["analyst"])
            )
        ).json()
        assert case["assigned_to_name"] == users["analyst"]["username"]
        assert case["concluded_by_name"] == users["admin"]["username"]

    async def test_a_note_names_its_author(self, client, users, worked_case):
        assert worked_case["note"]["user_name"] == users["analyst"]["username"]
        notes = (
            await client.get(
                f"/api/v1/trackers/{worked_case['case']['id']}/notes",
                headers=_auth(users["analyst"]),
            )
        ).json()
        assert [n["user_name"] for n in notes] == [users["analyst"]["username"]]

    async def test_the_audit_log_names_the_actor_and_the_assignee(self, client, users, worked_case):
        entries = (
            await client.get(
                f"/api/v1/trackers/{worked_case['case']['id']}/audit-log",
                headers=_auth(users["analyst"]),
            )
        ).json()
        by_action = {e["action"]: e for e in entries}
        assert by_action["created"]["actor_name"] == users["admin"]["username"]
        assert by_action["note_added"]["actor_name"] == users["analyst"]["username"]
        assert by_action["assigned"]["assigned_to_name"] == users["analyst"]["username"]

    async def test_an_id_with_no_user_row_resolves_to_no_name(
        self, client, db_pool, users, worked_case
    ):
        """A deleted account leaves a null name, so the client never falls back to the id."""
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE trackers SET assigned_to = $1 WHERE id = $2",
                str(uuid.uuid4()),
                worked_case["case"]["id"],
            )
        case = (
            await client.get(
                f"/api/v1/trackers/{worked_case['case']['id']}", headers=_auth(users["analyst"])
            )
        ).json()
        assert case["assigned_to_name"] is None


OTHER_ORG_ID = "org-case-identity-other"


@pytest.fixture
async def outsider(db_pool) -> AsyncIterator[dict[str, str]]:
    """A user of another organisation, whose username a Case must never reveal."""
    account = {"id": str(uuid.uuid4()), "username": f"outsider-{uuid.uuid4().hex[:8]}@case.test"}
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO organizations (id, name, slug, is_active, created_at, updated_at, "
            "labels) VALUES ($1, $1, $1, true, NOW(), NOW(), $2::jsonb) "
            "ON CONFLICT (id) DO NOTHING",
            OTHER_ORG_ID,
            LABELS_JSON,
        )
        await conn.execute(
            """
            INSERT INTO users (id, username, password_hash, role, org_id,
                               created_at, updated_at, labels)
            VALUES ($1, $2, 'not-a-real-hash', 'analyst', $3, NOW(), NOW(), $4::jsonb)
            """,
            account["id"],
            account["username"],
            OTHER_ORG_ID,
            LABELS_JSON,
        )
    yield account
    async with db_pool.acquire() as conn:
        await conn.execute("DELETE FROM users WHERE id = $1", account["id"])
        await conn.execute("DELETE FROM organizations WHERE id = $1", OTHER_ORG_ID)


class TestACaseNeverNamesAnotherOrganisationsUser:
    async def test_assigning_a_user_of_another_organisation_is_refused(
        self, client, make_topic, users, outsider
    ):
        topic_id = await make_topic(name="Case identity topic")
        case = await _open_case(client, topic_id, users["admin"])
        response = await client.patch(
            f"/api/v1/trackers/{case['id']}/assign",
            json={"assigned_to": outsider["id"]},
            headers=_auth(users["admin"]),
        )
        assert response.status_code == 422
        assert outsider["username"] not in response.text

    async def test_assigning_an_unknown_id_is_refused(self, client, make_topic, users):
        topic_id = await make_topic(name="Case identity topic")
        case = await _open_case(client, topic_id, users["admin"])
        response = await client.patch(
            f"/api/v1/trackers/{case['id']}/assign",
            json={"assigned_to": str(uuid.uuid4())},
            headers=_auth(users["admin"]),
        )
        assert response.status_code == 422

    async def test_unassigning_is_allowed(self, client, make_topic, users):
        topic_id = await make_topic(name="Case identity topic")
        case = await _open_case(client, topic_id, users["admin"])
        response = await client.patch(
            f"/api/v1/trackers/{case['id']}/assign",
            json={"assigned_to": None},
            headers=_auth(users["admin"]),
        )
        assert response.status_code == 200

    async def test_an_outsider_already_stored_on_a_case_is_not_named(
        self, client, db_pool, users, outsider, worked_case
    ):
        """Rows written before the check, or by hand, still resolve only inside the org."""
        case_id = worked_case["case"]["id"]
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE trackers SET assigned_to = $1, concluded_by = $1 WHERE id = $2",
                outsider["id"],
                case_id,
            )
            await conn.execute(
                "UPDATE tracker_audit_log SET actor_id = $1, detail = $2::jsonb "
                "WHERE tracker_id = $3 AND action = 'assigned'",
                outsider["id"],
                f'{{"assigned_to": "{outsider["id"]}"}}',
                case_id,
            )
            await conn.execute(
                "UPDATE tracker_notes SET user_id = $1 WHERE tracker_id = $2",
                outsider["id"],
                case_id,
            )
        headers = _auth(users["analyst"])
        responses = [
            await client.get(f"/api/v1/trackers/{case_id}", headers=headers),
            await client.get(
                "/api/v1/trackers",
                params={"topic_id": worked_case["topic_id"]},
                headers=headers,
            ),
            await client.get("/api/v1/trackers", params={"limit": 100}, headers=headers),
            await client.get(f"/api/v1/trackers/{case_id}/notes", headers=headers),
            await client.get(f"/api/v1/trackers/{case_id}/audit-log", headers=headers),
        ]
        for response in responses:
            assert response.status_code == 200, response.text
            assert outsider["username"] not in response.text, response.request.url


def _seed_sequence_statement() -> str:
    """The statement the capability seed runs to move the sequence past its cases."""
    text = CAPABILITY_SEED.read_text()
    match = re.search(r"SELECT setval\('tracker_case_seq'.*?;", text, re.DOTALL)
    assert match, "the capability seed must advance tracker_case_seq past its case numbers"
    return match.group(0)


class TestSeededCaseNumbers:
    async def test_a_generated_number_follows_the_seeded_ones(
        self, client, db_pool, make_topic, users
    ):
        topic_id = await make_topic(name="Case number topic")
        year = datetime.now(UTC).year
        async with db_pool.acquire() as conn:
            seq_now = await conn.fetchval(
                "SELECT CASE WHEN is_called THEN last_value ELSE last_value - 1 END "
                "FROM tracker_case_seq"
            )
            # A seeded number well above anything the sequence has handed out yet.
            seeded = seq_now + 40
            await conn.execute(
                """
                INSERT INTO trackers (id, case_number, org_id, topic_id, title,
                                      created_by, labels)
                VALUES ($1, $2, $3, $4, 'Seeded case', $5, $6::jsonb)
                """,
                str(uuid.uuid4()),
                f"TRK-{year}-{seeded:04d}",
                TEST_ORG_ID,
                topic_id,
                users["admin"]["id"],
                LABELS_JSON,
            )
            await conn.execute(_seed_sequence_statement())

        case = await _open_case(client, topic_id, users["admin"])

        match = CASE_NUMBER.match(case["case_number"])
        assert match, case["case_number"]
        assert int(match.group(1)) == seeded + 1

    async def test_the_seed_never_moves_the_sequence_backwards(self, db_pool):
        async with db_pool.acquire() as conn:
            before = await conn.fetchval("SELECT nextval('tracker_case_seq')")
            await conn.execute(_seed_sequence_statement())
            after = await conn.fetchval("SELECT nextval('tracker_case_seq')")
        assert after > before
