"""Signals endpoints — threshold-based intelligence notifications (Phase 2, criteria 2.14–2.20)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Optional

import structlog
from anveshak.db import DBConnection
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)

from ..auth.jwt import (
    TokenRefusalReason,
    TokenRefusedError,
    authenticate_token,
    is_token_revoked_fail_open,
)
from ..auth.rbac import require_org_context, require_role
from ..db import audit as audit_db
from ..db import signals as signals_db
from ..db import topics as topics_db
from ..db.pool import get_db, get_pool
from ..pagination import paginate_rows

log = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/signals", tags=["signals"])

# ---------------------------------------------------------------------------
# WebSocket connection registry
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Session:
    """A connected analyst session and the organisation its token belongs to."""

    websocket: WebSocket
    connected_at: datetime
    org_id: str


# Map of analyst_session_id to its session
_sessions: dict[str, _Session] = {}


async def broadcast_signal(signal: dict, org_id: str) -> None:
    """Push a new signal to the connected sessions of its organisation (criteria 2.18).

    org_id is the organisation of the signal's topic. A session of any other
    organisation never sees the signal, so its description cannot leak.
    Dead connections are cleaned up. Schema per criteria 2.19:
    {"type": "signal", "signal_id": ..., "topic_id": ..., "severity": ...}
    """
    dead: list[str] = []
    for session_id, session in list(_sessions.items()):
        if session.org_id != org_id:
            continue
        try:
            await session.websocket.send_json(signal)
        except Exception:
            dead.append(session_id)

    for session_id in dead:
        _sessions.pop(session_id, None)
        log.debug("signals.ws_dead_removed", session_id=session_id)


# ---------------------------------------------------------------------------
# WebSocket endpoint (criteria 2.17, 2.18, 2.20)
# ---------------------------------------------------------------------------

# Close codes the workbench acts on. Invalid, expired and revoked tokens mean
# the analyst must sign in again; no organisation means there is nothing to
# deliver. None of them is worth a reconnect. Issue #87.
WS_CLOSE_TOKEN_INVALID = 4001
WS_CLOSE_TOKEN_EXPIRED = 4002
WS_CLOSE_NO_ORG = 4003
WS_CLOSE_TOKEN_REVOKED = 4004

_CLOSE_CODE_FOR_REFUSAL: dict[TokenRefusalReason, int] = {
    "invalid": WS_CLOSE_TOKEN_INVALID,
    "expired": WS_CLOSE_TOKEN_EXPIRED,
    "revoked": WS_CLOSE_TOKEN_REVOKED,
}

# A keep-alive ping goes out this often, and revocation is re-checked before
# each one, so a revoked token loses its socket within one interval.
WS_PING_INTERVAL_S = 30.0


def _ws_redis(websocket: WebSocket) -> Any:
    """Redis for the revocation check, the same pool REST routes use."""
    return getattr(websocket.app.state, "arq_pool", None)


async def _refuse(websocket: WebSocket, session_id: str, code: int, reason: str) -> None:
    """Close a socket that will never be registered, with a code the browser sees.

    Closing before accept makes the server answer the handshake with HTTP 403,
    which a browser reports as close code 1006, indistinguishable from a
    network drop, so the workbench would reconnect forever. Accepting first
    lets the code through. Nothing is sent and nothing is registered, because
    the token has already been refused.
    """
    log.info("signals.ws_refused", session_id=session_id, code=code, reason=reason)
    await websocket.accept()
    await websocket.close(code=code)


async def _hold_until_token_ends(
    websocket: WebSocket, session_id: str, *, exp: float, jti: str, redis: Any
) -> None:
    """Ping the socket until its token expires or is revoked, then close it.

    The token is checked at connect and again before every ping: expiry by its
    exp claim, revocation through the same Redis blocklist REST uses. Returns
    when the socket has been closed; WebSocketDisconnect propagates.
    """
    while True:
        remaining = exp - datetime.now(UTC).timestamp()
        if remaining > 0:
            await asyncio.sleep(min(WS_PING_INTERVAL_S, remaining))
        reason: TokenRefusalReason
        if datetime.now(UTC).timestamp() >= exp:
            reason = "expired"
        elif await is_token_revoked_fail_open(redis, jti):
            reason = "revoked"
        else:
            await websocket.send_json({"type": "ping"})
            continue
        code = _CLOSE_CODE_FOR_REFUSAL[reason]
        log.info("signals.ws_closed", session_id=session_id, code=code, reason=f"token {reason}")
        await websocket.close(code=code)
        return


@router.websocket("/ws/{analyst_session_id}")
async def signal_websocket(
    websocket: WebSocket,
    analyst_session_id: str,
    token: str = Query(..., description="Bearer JWT token — same token used for REST endpoints"),
    since: str | None = Query(
        default=None, description="ISO datetime — replay missed signals after this timestamp"
    ),
    redis: Any = Depends(_ws_redis),
):
    """WebSocket endpoint for real-time signal delivery to analyst sessions.

    - Authenticated via ?token= query param (criteria 2.17), by the same check
      REST uses, revocation included
    - On connect: replays signals missed since `since` timestamp (criteria 2.20)
    - Sends keep-alive ping every 30s, re-checking revocation before each
    - Closes when the token expires or is revoked (issue #87)
    - Status flow: new → acknowledged → dismissed (criteria 2.14)
    """
    try:
        user_payload = await authenticate_token(token, redis)
    except TokenRefusedError as refused:
        await _refuse(
            websocket,
            analyst_session_id,
            _CLOSE_CODE_FOR_REFUSAL[refused.reason],
            f"token {refused.reason}",
        )
        return

    # Signals belong to an organisation, so a caller with none gets none. That
    # includes the super-admin, which reads no organisation's data (issue #82).
    ws_org_id = user_payload.get("org_id")
    if not ws_org_id:
        await _refuse(websocket, analyst_session_id, WS_CLOSE_NO_ORG, "no organisation in token")
        return

    await websocket.accept()

    session = _Session(websocket=websocket, connected_at=datetime.now(UTC), org_id=ws_org_id)
    _sessions[analyst_session_id] = session
    log.info("signals.ws_connected", session_id=analyst_session_id)

    try:
        # Replay missed signals if client provides a reconnect timestamp (criteria 2.20)
        if since:
            await _replay_missed(websocket, analyst_session_id, since, ws_org_id)
        await _hold_until_token_ends(
            websocket,
            analyst_session_id,
            exp=float(user_payload["exp"]),
            jti=user_payload["jti"],
            redis=redis,
        )
    except WebSocketDisconnect:
        log.info("signals.ws_disconnected", session_id=analyst_session_id)
    finally:
        # A reconnect under the same session id may already have replaced us.
        if _sessions.get(analyst_session_id) is session:
            del _sessions[analyst_session_id]


async def _replay_missed(websocket: WebSocket, session_id: str, since: str, org_id: str) -> None:
    """Send the organisation's signals created after `since` (criteria 2.20)."""
    try:
        since_dt = datetime.fromisoformat(since.replace("Z", "+00:00"))
        # A direct connection, released after the replay. A Depends(get_db)
        # connection would be held for the whole life of the socket.
        pool = get_pool()
        if pool is None:
            log.warning("signals.ws_replay_skipped", session_id=session_id, reason="no db pool")
            return
        async with pool.acquire() as conn:
            missed = await signals_db.get_missed_signals(conn, since_dt, org_id=org_id)
            for row in missed:
                await websocket.send_json(
                    {
                        "type": "signal_replay",
                        "signal_id": row["id"],
                        "topic_id": row["topic_id"],
                        "cluster_id": row["cluster_id"],
                        "signal_type": row["signal_type"],
                        "created_at": row["created_at"].isoformat(),
                    }
                )
            log.info("signals.ws_replay_sent", session_id=session_id, count=len(missed))
    except WebSocketDisconnect:
        raise
    except Exception as exc:
        log.warning("signals.ws_replay_failed", error=str(exc))


# ---------------------------------------------------------------------------
# REST endpoints
# ---------------------------------------------------------------------------


@router.get("")
async def list_signals(
    status: str = Query(default="new", pattern="^(new|acknowledged|dismissed)$"),
    topic_id: Optional[str] = Query(default=None, description="Filter signals to a specific topic"),
    since: Optional[datetime] = Query(
        default=None, description="ISO datetime — only return signals at or after this time"
    ),
    until: Optional[datetime] = Query(
        default=None, description="ISO datetime — only return signals at or before this time"
    ),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: DBConnection = Depends(get_db),
    user: dict = Depends(require_role("viewer", "analyst", "admin")),
):
    """List signals by status with optional time range and topic filter (criteria 2.14 status flow)."""
    if since is not None or until is not None:
        _since = since or datetime.min.replace(tzinfo=UTC)
        _until = until or datetime.now(UTC)
        org_id = require_org_context(user)
        if topic_id:
            await topics_db.verify_topic_access(db, topic_id, user)
        items = await signals_db.list_signals_filtered(
            db, status, _since, _until, topic_id=topic_id, org_id=org_id
        )
        return paginate_rows(items, len(items), 0, len(items) or limit)
    if topic_id:
        await topics_db.verify_topic_access(db, topic_id, user)
        items, total = await signals_db.list_signals_by_topic(db, status, topic_id, limit, offset)
        return paginate_rows(items, total, offset, limit)
    # A token with no org is broken: 400 beats silently listing nothing.
    org_id = require_org_context(user)
    items, total = await signals_db.list_signals_by_org(db, status, org_id, limit, offset)
    return paginate_rows(items, total, offset, limit)


@router.get("/daily-counts")
async def daily_signal_counts(
    status: str = Query(default="new", pattern="^(new|acknowledged|dismissed)$"),
    since: datetime = Query(..., description="ISO datetime — start of range"),
    until: datetime = Query(..., description="ISO datetime — end of range"),
    db: DBConnection = Depends(get_db),
    user: dict = Depends(require_role("viewer", "analyst", "admin")),
):
    """Return per-day signal counts for the calendar strip (no LIMIT, lightweight)."""
    org_id = require_org_context(user)
    return await signals_db.daily_signal_counts(db, status, since, until, org_id=org_id)


async def _verify_signal_access(db: DBConnection, signal_id: str, user: dict) -> None:
    """404 unless the signal exists and its topic belongs to the caller's org.

    A foreign signal answers the same 404 as a missing one, so its existence
    does not leak either.
    """
    topic_id = await signals_db.get_signal_topic_id(db, signal_id)
    if topic_id is None:
        raise HTTPException(status_code=404, detail="Signal not found")
    try:
        await topics_db.verify_topic_access(db, topic_id, user)
    except HTTPException as exc:
        raise HTTPException(status_code=404, detail="Signal not found") from exc


@router.get("/{signal_id}")
async def get_signal(
    signal_id: str,
    db: DBConnection = Depends(get_db),
    user: dict = Depends(require_role("viewer", "analyst", "admin")),
):
    """Fetch a single signal by ID."""
    await _verify_signal_access(db, signal_id, user)
    signal = await signals_db.get_signal(db, signal_id)
    if not signal:
        raise HTTPException(status_code=404, detail="Signal not found")
    return signal


@router.get("/{signal_id}/connections")
async def get_signal_connections(
    signal_id: str,
    db: DBConnection = Depends(get_db),
    user: dict = Depends(require_role("viewer", "analyst", "admin")),
):
    """Return graph data (nodes + edges) for a signal's connections."""
    await _verify_signal_access(db, signal_id, user)
    return await signals_db.get_signal_connections(db, signal_id)


@router.patch("/{signal_id}/acknowledge")
async def acknowledge_signal(
    signal_id: str,
    request: Request,
    db: DBConnection = Depends(get_db),
    user: dict = Depends(require_role("analyst", "admin")),
):
    """Transition signal: new → acknowledged (criteria 2.15)."""
    await _verify_signal_access(db, signal_id, user)
    row = await signals_db.acknowledge_signal(db, signal_id, datetime.now(UTC))
    if not row:
        raise HTTPException(status_code=404, detail="Signal not found or not in 'new' state")
    await audit_db.log_action(
        db,
        user["sub"],
        "signal.acknowledge",
        "signal",
        signal_id,
        ip_address=request.client.host if request.client else "",
    )
    return {"signal_id": signal_id, "status": "acknowledged"}


@router.patch("/{signal_id}/dismiss")
async def dismiss_signal(
    signal_id: str,
    request: Request,
    db: DBConnection = Depends(get_db),
    user: dict = Depends(require_role("analyst", "admin")),
):
    """Transition signal: new|acknowledged → dismissed (criteria 2.16)."""
    await _verify_signal_access(db, signal_id, user)
    row = await signals_db.dismiss_signal(db, signal_id, datetime.now(UTC))
    if not row:
        raise HTTPException(
            status_code=404,
            detail="Signal not found or already dismissed",
        )
    await audit_db.log_action(
        db,
        user["sub"],
        "signal.dismiss",
        "signal",
        signal_id,
        ip_address=request.client.host if request.client else "",
    )
    return {"signal_id": signal_id, "status": "dismissed"}
