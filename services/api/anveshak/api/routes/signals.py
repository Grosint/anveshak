"""Signals endpoints — threshold-based intelligence notifications (Phase 2, criteria 2.14–2.20)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Optional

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

from ..auth.rbac import get_user_org, is_super_admin, require_org_context, require_role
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


@router.websocket("/ws/{analyst_session_id}")
async def signal_websocket(
    websocket: WebSocket,
    analyst_session_id: str,
    token: str = Query(..., description="Bearer JWT token — same token used for REST endpoints"),
    since: str | None = Query(
        default=None, description="ISO datetime — replay missed signals after this timestamp"
    ),
):
    """WebSocket endpoint for real-time signal delivery to analyst sessions.

    - Authenticated via ?token= query param (criteria 2.17)
    - On connect: replays signals missed since `since` timestamp (criteria 2.20)
    - Sends keep-alive ping every 30s
    - Status flow: new → acknowledged → dismissed (criteria 2.14)
    """
    from ..auth.jwt import verify_token

    try:
        user_payload = verify_token(token)
    except Exception:
        await websocket.close(code=4001)
        return

    if not isinstance(user_payload, dict):
        await websocket.close(code=4001)
        return

    # Signals belong to an organisation, so a caller with none gets none. That
    # includes the super-admin, which reads no organisation's data (issue #82).
    ws_org_id = user_payload.get("org_id")
    if not ws_org_id:
        log.info(
            "signals.ws_refused",
            session_id=analyst_session_id,
            role=user_payload.get("role", ""),
            reason="no organisation in token",
        )
        await websocket.close(code=4003)
        return

    await websocket.accept()

    connected_at = datetime.now(UTC)
    _sessions[analyst_session_id] = _Session(
        websocket=websocket, connected_at=connected_at, org_id=ws_org_id
    )
    log.info("signals.ws_connected", session_id=analyst_session_id)

    # Replay missed signals if client provides a reconnect timestamp (criteria 2.20)
    if since:
        try:
            since_dt = datetime.fromisoformat(since.replace("Z", "+00:00"))
            # Fetch from DB using a direct connection — websocket handler can't use Depends
            pool = get_pool()
            if pool:
                async with pool.acquire() as conn:
                    missed = await signals_db.get_missed_signals(conn, since_dt, org_id=ws_org_id)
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
                    log.info(
                        "signals.ws_replay_sent",
                        session_id=analyst_session_id,
                        count=len(missed),
                    )
        except Exception as exc:
            log.warning("signals.ws_replay_failed", error=str(exc))

    try:
        while True:
            await asyncio.sleep(30)
            await websocket.send_json({"type": "ping"})
    except WebSocketDisconnect:
        _sessions.pop(analyst_session_id, None)
        log.info("signals.ws_disconnected", session_id=analyst_session_id)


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
        _org_id = None if is_super_admin(user) else get_user_org(user)
        items = await signals_db.list_signals_filtered(
            db, status, _since, _until, topic_id=topic_id, org_id=_org_id
        )
        return paginate_rows(items, len(items), 0, len(items) or limit)
    if topic_id:
        await topics_db.verify_topic_access(db, topic_id, user)
        items, total = await signals_db.list_signals(db, status, limit, offset, topic_id=topic_id)
        return paginate_rows(items, total, offset, limit)
    if is_super_admin(user):
        items, total = await signals_db.list_signals(db, status, limit, offset)
        return paginate_rows(items, total, offset, limit)
    # Super-admin already returned above, so a non-super-admin with no org is a
    # broken token: 400 beats silently listing nothing.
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
    org_id = None if is_super_admin(user) else get_user_org(user)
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
