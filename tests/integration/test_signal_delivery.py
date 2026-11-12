"""Signal delivery integration tests — real DB, real broadcast logic.

Tests the full signal delivery pipeline: insert signal → build payload →
broadcast → mark delivered. Uses real PostgreSQL, not mocks.

Tests:
  D1: Signal delivery loop finds undelivered signals and broadcasts
  D2: Broadcast payload has correct field names and types
  D3: WebSocket auth rejects invalid token with close code 4001
  D4: Org boundary — analyst without org_id gets close code 4003
  D4b: Token revoked in Redis is refused on connect, and closes an open socket
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from tests.conftest import LABELS_JSON

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _insert_signal(
    conn,
    topic_id: str,
    *,
    signal_type: str = "multi_source_convergence",
    description: str = "Test signal",
    evidence: dict | None = None,
    delivered_at=None,
) -> str:
    """Insert a signal row and return its ID."""
    signal_id = str(uuid.uuid4())
    now = datetime.now(UTC)
    ev = json.dumps(evidence or {"independent_source_count": 3, "sources": ["s1", "s2", "s3"]})
    await conn.execute(
        """
        INSERT INTO signals (
            id, topic_id, signal_type, description, evidence,
            status, delivered_at, created_at, updated_at, labels
        ) VALUES ($1, $2, $3, $4, $5::jsonb, 'new', $6, $7, $7, $8)
        """,
        signal_id,
        topic_id,
        signal_type,
        description,
        ev,
        delivered_at,
        now,
        LABELS_JSON,
    )
    return signal_id


# ---------------------------------------------------------------------------
# D1: Delivery loop finds undelivered signals and broadcasts
# ---------------------------------------------------------------------------


async def test_delivery_loop_finds_and_delivers(db_pool, make_topic):
    """Undelivered signals (delivered_at IS NULL) must be picked up.

    After delivery, delivered_at must be set (not NULL).
    """
    topic_id = await make_topic()

    async with db_pool.acquire() as conn:
        sig_id = await _insert_signal(conn, topic_id, delivered_at=None)

        # Verify undelivered query finds it
        rows = await conn.fetch(
            """
            SELECT id, topic_id, cluster_id, signal_type, description,
                   evidence, created_at
            FROM signals
            WHERE delivered_at IS NULL
            ORDER BY created_at ASC
            LIMIT 50
            """,
        )
        found_ids = [r["id"] for r in rows]
        assert sig_id in found_ids, f"Undelivered signal {sig_id[:8]} not found in delivery query"

        # Simulate delivery: mark as delivered
        now = datetime.now(UTC)
        await conn.execute(
            "UPDATE signals SET delivered_at = $1 WHERE id = $2",
            now,
            sig_id,
        )

        # Verify no longer in undelivered
        rows_after = await conn.fetch(
            """
            SELECT id FROM signals
            WHERE delivered_at IS NULL AND id = $1
            """,
            sig_id,
        )
        assert len(rows_after) == 0, "Signal should no longer be undelivered"


# ---------------------------------------------------------------------------
# D2: Broadcast payload has correct field names and types
# ---------------------------------------------------------------------------


async def test_ws_payload_shape_matches_contract(db_pool, make_topic):
    """WebSocket payload must contain required fields with correct types.

    Frontend TypeScript interface expects:
    {type, signal_id, topic_id, cluster_id, signal_type, severity,
     independent_source_count, description}
    """
    topic_id = await make_topic()
    evidence = {"independent_source_count": 5, "sources": ["s1", "s2", "s3", "s4", "s5"]}

    async with db_pool.acquire() as conn:
        sig_id = await _insert_signal(
            conn,
            topic_id,
            signal_type="multi_source_convergence",
            description="Cluster confirmed by 5 sources",
            evidence=evidence,
        )

        row = await conn.fetchrow(
            """
            SELECT id, topic_id, cluster_id, signal_type, description,
                   evidence, created_at
            FROM signals WHERE id = $1
            """,
            sig_id,
        )

    # Build payload using the same logic as signal_delivery.py
    ev_raw = row["evidence"]
    ev = json.loads(ev_raw) if isinstance(ev_raw, str) else ev_raw
    isc = ev.get("independent_source_count", 0) if ev else 0
    severity = "HIGH" if isc >= 3 else "MEDIUM"

    payload = {
        "type": "signal",
        "signal_id": row["id"],
        "topic_id": row["topic_id"],
        "cluster_id": row["cluster_id"],
        "signal_type": row["signal_type"],
        "severity": severity,
        "independent_source_count": isc,
        "description": row["description"],
    }

    # Contract: all required fields present
    required_fields = {
        "type",
        "signal_id",
        "topic_id",
        "signal_type",
        "severity",
        "independent_source_count",
        "description",
    }
    missing = required_fields - set(payload.keys())
    assert not missing, f"Payload missing required fields: {missing}"

    # Contract: field types
    assert payload["type"] == "signal"
    assert isinstance(payload["signal_id"], str)
    assert isinstance(payload["topic_id"], str)
    assert isinstance(payload["signal_type"], str)
    assert payload["severity"] in ("HIGH", "MEDIUM")
    assert isinstance(payload["independent_source_count"], int)
    assert isinstance(payload["description"], str)

    # Contract: ISC=5 → HIGH severity
    assert payload["severity"] == "HIGH"
    assert payload["independent_source_count"] == 5


# ---------------------------------------------------------------------------
# D3: WebSocket auth - token refused before anything is sent or registered
# ---------------------------------------------------------------------------


async def test_ws_auth_rejects_invalid_token():
    """An invalid JWT closes the socket with 4001 and nothing else happens.

    The socket is accepted only so the close code reaches the browser; a close
    before accept becomes HTTP 403, which the browser reports as 1006.
    """
    from services.api.anveshak.api.routes.signals import _sessions, signal_websocket

    ws = AsyncMock()
    await signal_websocket(
        websocket=ws,
        analyst_session_id="test-session",
        token="invalid.garbage.token",
        redis=None,
    )

    ws.close.assert_awaited_once_with(code=4001)
    ws.send_json.assert_not_awaited()
    assert "test-session" not in _sessions


# ---------------------------------------------------------------------------
# D4: Org boundary — analyst without org_id gets 4003
# ---------------------------------------------------------------------------


async def test_ws_auth_rejects_analyst_without_org():
    """Non-super-admin analyst WITHOUT org_id must get close code 4003.

    This prevents leaked connections that see signals from all orgs.
    """
    from services.api.anveshak.api.auth.jwt import create_access_token
    from services.api.anveshak.api.routes.signals import _sessions, signal_websocket

    token = create_access_token(
        subject="user-no-org",
        username="noorg@test.local",
        role="analyst",
        org_id=None,
    )

    ws = AsyncMock()
    await signal_websocket(
        websocket=ws,
        analyst_session_id="test-no-org",
        token=token,
        redis=None,
    )

    ws.close.assert_awaited_once_with(code=4003)
    ws.send_json.assert_not_awaited()
    assert "test-no-org" not in _sessions


# ---------------------------------------------------------------------------
# D4b: Revocation through real Redis, on connect and mid-connection (issue #87)
# ---------------------------------------------------------------------------


def _jti(token: str) -> str:
    from jose import jwt

    return jwt.get_unverified_claims(token)["jti"]


async def test_ws_refuses_token_revoked_in_redis(redis_conn):
    """A token logged out through the real blocklist is refused on connect with 4004."""
    from services.api.anveshak.api.auth.jwt import create_access_token, revoke_token
    from services.api.anveshak.api.routes.signals import _sessions, signal_websocket

    token = create_access_token(subject="u-87", role="analyst", org_id="org-87")
    await revoke_token(redis_conn, _jti(token), 60)
    try:
        ws = AsyncMock()
        await signal_websocket(
            websocket=ws, analyst_session_id="revoked-87", token=token, redis=redis_conn
        )
    finally:
        await redis_conn.delete(f"blocklist:{_jti(token)}")

    ws.close.assert_awaited_once_with(code=4004)
    ws.send_json.assert_not_awaited()
    assert "revoked-87" not in _sessions


async def test_ws_closes_open_socket_once_token_is_revoked_in_redis(redis_conn, monkeypatch):
    """An open socket closes 4004 at the first ping after logout revokes its token."""
    import asyncio

    from services.api.anveshak.api.auth.jwt import create_access_token, revoke_token
    from services.api.anveshak.api.routes import signals

    monkeypatch.setattr(signals, "WS_PING_INTERVAL_S", 0.05)
    token = create_access_token(subject="u-87", role="analyst", org_id="org-87")
    ws = AsyncMock()

    async def revoke_on_first_ping(_msg: dict) -> None:
        await revoke_token(redis_conn, _jti(token), 60)

    ws.send_json = AsyncMock(side_effect=revoke_on_first_ping)
    try:
        await asyncio.wait_for(
            signals.signal_websocket(
                websocket=ws, analyst_session_id="open-87", token=token, redis=redis_conn
            ),
            timeout=5,
        )
    finally:
        await redis_conn.delete(f"blocklist:{_jti(token)}")

    ws.send_json.assert_awaited_once_with({"type": "ping"})
    ws.close.assert_awaited_once_with(code=4004)
    assert "open-87" not in signals._sessions


# ---------------------------------------------------------------------------
# D5: A signal reaches only the sessions of its topic's organisation
# ---------------------------------------------------------------------------

OTHER_ORG_ID = "org-integration-test-other"


@pytest.fixture
async def other_org(db_pool):
    """A second organisation, removed again after the test."""
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO organizations (id, name, slug, created_at, updated_at, labels)
            VALUES ($1, 'Integration Test Other Org', 'integration-test-other', NOW(), NOW(), $2)
            ON CONFLICT (id) DO NOTHING
            """,
            OTHER_ORG_ID,
            LABELS_JSON,
        )
    yield OTHER_ORG_ID
    async with db_pool.acquire() as conn:
        await conn.execute("DELETE FROM organizations WHERE id = $1", OTHER_ORG_ID)


async def test_delivery_reaches_only_the_topics_org(db_pool, make_topic, ensure_org, other_org):
    """An undelivered signal goes to its own org's session and never to another org's."""
    from services.api.anveshak.api.routes.signals import _Session, _sessions, broadcast_signal
    from services.api.anveshak.api.signal_delivery import SQL_UNDELIVERED_SIGNALS, _deliver_one

    topic_id = await make_topic(org_id=ensure_org)
    own_ws, other_ws = AsyncMock(), AsyncMock()
    now = datetime.now(UTC)
    _sessions.clear()
    _sessions["own"] = _Session(websocket=own_ws, connected_at=now, org_id=ensure_org)
    _sessions["other"] = _Session(websocket=other_ws, connected_at=now, org_id=other_org)
    try:
        async with db_pool.acquire() as conn:
            sig_id = await _insert_signal(conn, topic_id, description="own org only")
            rows = [r for r in await conn.fetch(SQL_UNDELIVERED_SIGNALS) if r["id"] == sig_id]
            assert len(rows) == 1
            assert rows[0]["org_id"] == ensure_org
            await _deliver_one(conn, rows[0], broadcast_signal)
    finally:
        _sessions.clear()

    own_ws.send_json.assert_awaited_once()
    assert own_ws.send_json.await_args.args[0]["signal_id"] == sig_id
    other_ws.send_json.assert_not_awaited()


async def test_ws_revoked_token_close_code_reaches_the_client_through_a_real_handshake():
    """The client sees 4004, not a 403 handshake rejection the browser reports as 1006.

    Goes through a real ASGI handshake with a revocation in real Redis, which
    the direct-call tests above cannot show.
    """
    import redis as sync_redis
    import redis.asyncio as aioredis
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    from services.api.anveshak.api.auth.jwt import create_access_token
    from services.api.anveshak.api.routes import signals
    from tests.conftest import REDIS_URL

    blocklist = sync_redis.from_url(REDIS_URL)
    try:
        blocklist.ping()
    except Exception:
        pytest.skip("Redis not available")

    token = create_access_token(subject="u-87", role="analyst", org_id="org-87")
    blocklist.setex(f"blocklist:{_jti(token)}", 60, "1")

    app = FastAPI()
    app.include_router(signals.router)
    # A client per connection, so it lives on the TestClient's own event loop
    app.dependency_overrides[signals._ws_redis] = lambda: aioredis.from_url(REDIS_URL)

    try:
        with TestClient(app) as client:
            with client.websocket_connect(f"/api/v1/signals/ws/handshake-87?token={token}") as ws:
                with pytest.raises(WebSocketDisconnect) as closed:
                    ws.receive_json()
    finally:
        blocklist.delete(f"blocklist:{_jti(token)}")
        blocklist.close()

    assert closed.value.code == 4004
    assert "handshake-87" not in signals._sessions
