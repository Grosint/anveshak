"""Tests for WebSocket signal broadcast in services/api/anveshak/api/routes/signals.py.

Validates broadcast delivery, dead connection cleanup, empty session handling,
and that a signal reaches only the sessions of its own organisation.
Also that a socket's token is checked like REST checks it, for the socket's
whole life (issue #87).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from structlog.testing import capture_logs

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
    """No organisation means no signals: close 4003, send and register nothing.

    The super-admin belongs to no organisation and reads no organisation's
    data (issue #82), so it is refused like any other caller without one.
    """
    from services.api.anveshak.api.auth.jwt import create_access_token
    from services.api.anveshak.api.routes.signals import signal_websocket

    token = create_access_token(subject="u-1", username="u@test.local", role=role, org_id=None)
    ws = AsyncMock()

    await signal_websocket(
        websocket=ws, analyst_session_id="no-org", token=token, since=None, redis=None
    )

    ws.close.assert_awaited_once_with(code=4003)
    ws.send_json.assert_not_awaited()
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


# ---------------------------------------------------------------------------
# Issue #87: the token is checked like REST does, for the life of the socket
# ---------------------------------------------------------------------------


def _token(expires_delta: timedelta | None = None) -> str:
    from services.api.anveshak.api.auth.jwt import create_access_token

    return create_access_token(
        subject="u-1", role="analyst", org_id=ORG_A, expires_delta=expires_delta
    )


def _redis(*answers: int) -> AsyncMock:
    """Redis whose blocklist lookups answer each of `answers` in turn, then the last."""
    redis = AsyncMock()
    replies = list(answers)

    async def exists(_key: str) -> int:
        return replies.pop(0) if len(replies) > 1 else replies[0]

    redis.exists = AsyncMock(side_effect=exists)
    return redis


def _ordered_ws() -> tuple[AsyncMock, list[str]]:
    """A mock socket recording the order of accept, send_json and close."""
    calls: list[str] = []
    ws = AsyncMock()
    ws.accept = AsyncMock(side_effect=lambda: calls.append("accept"))
    ws.send_json = AsyncMock(side_effect=lambda msg: calls.append(f"send:{msg['type']}"))
    ws.close = AsyncMock(side_effect=lambda code: calls.append(f"close:{code}"))
    return ws, calls


@pytest.fixture
def fast_pings(monkeypatch: pytest.MonkeyPatch) -> None:
    from services.api.anveshak.api.routes import signals

    monkeypatch.setattr(signals, "WS_PING_INTERVAL_S", 0.01)


async def _connect(ws: AsyncMock, token: str, redis: AsyncMock | None) -> None:
    from services.api.anveshak.api.routes.signals import signal_websocket

    await asyncio.wait_for(
        signal_websocket(
            websocket=ws, analyst_session_id="s-87", token=token, since=None, redis=redis
        ),
        timeout=5,
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("token_factory", "redis", "code", "reason"),
    [
        (lambda: _token(), _redis(1), 4004, "token revoked"),
        (lambda: _token(timedelta(seconds=-1)), _redis(0), 4002, "token expired"),
        (lambda: "not.a.jwt", _redis(0), 4001, "token invalid"),
    ],
    ids=["revoked", "expired", "invalid"],
)
async def test_websocket_refuses_token_rest_would_refuse(
    token_factory: Callable[[], str], redis: AsyncMock, code: int, reason: str
) -> None:
    """Refused on connect with the reason's code, nothing sent or registered, logged at INFO.

    The socket is accepted only so the close code reaches the browser: a close
    before accept becomes HTTP 403, which the browser reports as 1006.
    """
    ws, calls = _ordered_ws()

    with capture_logs() as logs:
        await _connect(ws, token_factory(), redis)

    assert calls == ["accept", f"close:{code}"]
    assert "s-87" not in _sessions
    refused = [e for e in logs if e["event"] == "signals.ws_refused"]
    assert refused == [
        {
            "event": "signals.ws_refused",
            "log_level": "info",
            "session_id": "s-87",
            "code": code,
            "reason": reason,
        }
    ]


@pytest.mark.unit
async def test_websocket_closes_within_one_ping_of_revocation(fast_pings) -> None:
    """Revocation is re-checked before each ping; once revoked the socket closes 4004."""
    ws, calls = _ordered_ws()
    # connect: not revoked; first ping: not revoked; second: revoked
    redis = _redis(0, 0, 1)

    with capture_logs() as logs:
        await _connect(ws, _token(), redis)

    assert calls == ["accept", "send:ping", "close:4004"]
    assert "s-87" not in _sessions
    assert {
        "event": "signals.ws_closed",
        "log_level": "info",
        "session_id": "s-87",
        "code": 4004,
        "reason": "token revoked",
    } in logs


@pytest.mark.unit
async def test_websocket_closes_when_token_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    """The socket closes 4002 at its token's exp, without waiting for a ping."""
    from services.api.anveshak.api.routes import signals

    monkeypatch.setattr(signals, "WS_PING_INTERVAL_S", 60.0)
    ws, calls = _ordered_ws()

    with capture_logs() as logs:
        await _connect(ws, _token(timedelta(seconds=1)), _redis(0))

    assert calls == ["accept", "close:4002"]
    assert "s-87" not in _sessions
    assert {
        "event": "signals.ws_closed",
        "log_level": "info",
        "session_id": "s-87",
        "code": 4002,
        "reason": "token expired",
    } in logs


@pytest.mark.unit
async def test_websocket_stays_open_while_redis_is_down(fast_pings) -> None:
    """Revocation fails open like REST: pings continue, and the failure is logged."""
    from services.api.anveshak.api.routes.signals import _hold_until_token_ends

    ws, calls = _ordered_ws()
    redis = AsyncMock()
    redis.exists = AsyncMock(side_effect=ConnectionError("redis down"))
    exp = datetime.now(UTC).timestamp() + 0.1

    with capture_logs() as logs:
        await asyncio.wait_for(
            _hold_until_token_ends(ws, "s-87", exp=exp, jti="j-1", redis=redis), timeout=5
        )

    assert calls.count("send:ping") >= 2
    assert calls[-1] == "close:4002"
    assert any(e["event"] == "auth.revocation_check_failed" for e in logs)


@pytest.mark.unit
async def test_websocket_disconnect_deregisters_session(fast_pings) -> None:
    from fastapi import WebSocketDisconnect

    ws = AsyncMock()
    ws.send_json = AsyncMock(side_effect=WebSocketDisconnect(code=1001))

    await _connect(ws, _token(), _redis(0))

    assert "s-87" not in _sessions


@pytest.mark.unit
async def test_closing_socket_leaves_a_reconnect_under_same_id_registered(fast_pings) -> None:
    """A reconnect may have replaced the session; the old socket must not evict it."""
    newer = _session(_make_ws())
    ws = AsyncMock()

    async def replaced_then_gone(_msg: dict) -> None:
        _sessions["s-87"] = newer
        raise WebSocketDisconnect(code=1001)

    from fastapi import WebSocketDisconnect

    ws.send_json = AsyncMock(side_effect=replaced_then_gone)

    await _connect(ws, _token(), _redis(0))

    assert _sessions["s-87"] is newer
