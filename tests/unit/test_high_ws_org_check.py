"""Unit tests for WebSocket org boundary check — HIGH-8.

A JWT missing org_id is rejected with code 4003, whatever its role.
The super-admin belongs to no organisation and reads no organisation's data
(issue #82), so it is refused too rather than shown every org's signals.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

pytestmark = pytest.mark.unit


def _make_ws():
    ws = AsyncMock()
    ws.accept = AsyncMock()
    ws.close = AsyncMock()
    ws.send_json = AsyncMock()
    return ws


def _token(role: str, org_id: str | None) -> str:
    from anveshak.api.auth.jwt import create_access_token

    return create_access_token(subject="user-1", role=role, org_id=org_id)


class TestWebSocketOrgBoundary:
    @pytest.mark.asyncio
    async def test_analyst_without_org_id_rejected(self):
        """Non-super-admin with missing org_id → close 4003, nothing sent."""
        from anveshak.api.routes.signals import signal_websocket

        ws = _make_ws()
        await signal_websocket(ws, "session-1", token=_token("analyst", None), redis=None)

        ws.close.assert_awaited_once_with(code=4003)
        ws.send_json.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_super_admin_without_org_id_rejected(self):
        """Super-admin has no org, so it gets close 4003 and never sees a signal."""
        from anveshak.api.routes.signals import signal_websocket

        ws = _make_ws()
        await signal_websocket(ws, "session-1", token=_token("super-admin", None), redis=None)

        ws.close.assert_awaited_once_with(code=4003)
        ws.send_json.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_analyst_with_org_id_accepted(self):
        """Normal analyst with org_id → accepted, held open and pinged."""
        from anveshak.api.routes.signals import signal_websocket

        ws = _make_ws()
        ws.send_json = AsyncMock(side_effect=Exception("break loop"))
        with (
            patch("anveshak.api.routes.signals.WS_PING_INTERVAL_S", 0.0),
            pytest.raises(Exception, match="break loop"),
        ):
            await signal_websocket(ws, "session-1", token=_token("analyst", "org-1"), redis=None)

        ws.accept.assert_awaited_once()
        ws.close.assert_not_awaited()
