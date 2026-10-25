"""Tests for WebSocket signal broadcast in services/api/anveshak/api/routes/signals.py.

Validates broadcast delivery, dead connection cleanup, empty session handling,
and that a signal reaches only the sessions of its own organisation.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from services.api.anveshak.api.routes.signals import _Session, _sessions, broadcast_signal

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _clear_sessions():
    """Ensure _sessions is empty before and after each test."""
    _sessions.clear()
    yield
    _sessions.clear()


ORG_A = "org-a"
ORG_B = "org-b"


def _session(ws: AsyncMock, org_id: str = ORG_A) -> _Session:
    return _Session(websocket=ws, connected_at=datetime.now(UTC), org_id=org_id)


def _make_ws(*, healthy: bool = True) -> AsyncMock:
    """Create a mock WebSocket. If not healthy, send_json raises."""
    ws = AsyncMock()
    if not healthy:
        ws.send_json = AsyncMock(side_effect=Exception("Connection closed"))
    return ws


# ---- Test 1: Broadcast sends to all sessions ----


@pytest.mark.unit
async def test_broadcast_signal_sends_to_all_sessions() -> None:
    """Two connected sessions should both receive the signal payload."""
    ws1 = _make_ws()
    ws2 = _make_ws()
    _sessions["session-1"] = _session(ws1)
    _sessions["session-2"] = _session(ws2)

    signal = {"type": "signal", "signal_id": "sig-001", "severity": "high"}
    await broadcast_signal(signal, ORG_A)

    ws1.send_json.assert_awaited_once_with(signal)
    ws2.send_json.assert_awaited_once_with(signal)
    # Both sessions should remain
    assert "session-1" in _sessions
    assert "session-2" in _sessions


# ---- Test 2: Dead connection is removed ----


@pytest.mark.unit
async def test_broadcast_signal_removes_dead_sessions() -> None:
    """A session that raises on send_json gets removed from _sessions."""
    ws_healthy = _make_ws()
    ws_dead = _make_ws(healthy=False)
    _sessions["alive"] = _session(ws_healthy)
    _sessions["dead"] = _session(ws_dead)

    signal = {"type": "signal", "signal_id": "sig-002"}
    await broadcast_signal(signal, ORG_A)

    # Healthy session still present, dead one removed
    assert "alive" in _sessions
    assert "dead" not in _sessions
    # Healthy one still received the signal
    ws_healthy.send_json.assert_awaited_once_with(signal)


# ---- Test 3: Empty sessions -> no error ----


@pytest.mark.unit
async def test_broadcast_signal_empty_sessions() -> None:
    """Broadcasting with no connected sessions should not raise."""
    assert len(_sessions) == 0
    await broadcast_signal({"type": "signal", "signal_id": "sig-003"}, ORG_A)
    # No exception, still empty
    assert len(_sessions) == 0


# ---- Test 4: A signal reaches only its own organisation ----


@pytest.mark.unit
async def test_broadcast_signal_skips_other_orgs_sessions() -> None:
    """An org B session must never receive org A's signal, nor be dropped for it."""
    ws_a = _make_ws()
    ws_b = _make_ws()
    _sessions["a"] = _session(ws_a, ORG_A)
    _sessions["b"] = _session(ws_b, ORG_B)

    signal = {"type": "signal", "signal_id": "sig-004", "description": "org A only"}
    await broadcast_signal(signal, ORG_A)

    ws_a.send_json.assert_awaited_once_with(signal)
    ws_b.send_json.assert_not_awaited()
    assert "b" in _sessions


# ---- Test 5: Every caller without an organisation is refused ----


@pytest.mark.unit
@pytest.mark.parametrize("role", ["super-admin", "admin", "analyst", "viewer"])
async def test_websocket_refuses_caller_without_org(role: str) -> None:
    """No organisation means no signals: close 4003 before accept, register nothing.

    The super-admin belongs to no organisation and reads no organisation's
    data (issue #82), so it is refused like any other caller without one.
    """
    from services.api.anveshak.api.auth.jwt import create_access_token
    from services.api.anveshak.api.routes.signals import signal_websocket

    token = create_access_token(subject="u-1", username="u@test.local", role=role, org_id=None)
    ws = AsyncMock()

    await signal_websocket(websocket=ws, analyst_session_id="no-org", token=token, since=None)

    ws.accept.assert_not_awaited()
    ws.close.assert_awaited_once_with(code=4003)
    assert "no-org" not in _sessions


# ---- Test 6: The delivery loop routes each signal by its topic's organisation ----


@pytest.mark.unit
def test_undelivered_signals_sql_reads_topic_org() -> None:
    """The delivery query must carry the organisation of each signal's topic."""
    from services.api.anveshak.api.signal_delivery import SQL_UNDELIVERED_SIGNALS

    sql = " ".join(SQL_UNDELIVERED_SIGNALS.lower().split())
    assert "join topics t on t.id = s.topic_id" in sql
    assert "t.org_id" in sql


@pytest.mark.unit
async def test_deliver_one_broadcasts_to_the_topics_org() -> None:
    """_deliver_one hands broadcast the topic's organisation, not just the payload."""
    from services.api.anveshak.api.signal_delivery import _deliver_one

    row = {
        "id": "sig-006",
        "topic_id": "topic-a",
        "org_id": ORG_A,
        "cluster_id": None,
        "signal_type": "emergence",
        "description": "org A only",
        "evidence": {"independent_source_count": 3},
        "created_at": datetime.now(UTC),
    }
    conn = AsyncMock()
    broadcast = AsyncMock()

    await _deliver_one(conn, row, broadcast)

    broadcast.assert_awaited_once()
    payload, org_id = broadcast.await_args.args
    assert org_id == ORG_A
    assert payload["signal_id"] == "sig-006"
    assert "org_id" not in payload
    conn.execute.assert_awaited_once()
