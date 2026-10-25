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


class TestWebSocketOrgBoundary:
    @pytest.mark.asyncio
    async def test_analyst_without_org_id_rejected(self):
        """Non-super-admin with missing org_id → close 4003."""
        from anveshak.api.routes.signals import signal_websocket

        ws = _make_ws()
        payload = {"sub": "user-1", "role": "analyst"}  # no org_id!

        with patch("anveshak.api.auth.jwt.verify_token", return_value=payload) as _:
            await signal_websocket(ws, "session-1", token="fake.jwt")

        ws.close.assert_called_once()
        close_code = ws.close.call_args[1].get("code") or ws.close.call_args[0][0]
        assert close_code == 4003

    @pytest.mark.asyncio
    async def test_super_admin_without_org_id_rejected(self):
        """Super-admin has no org, so it gets close 4003 and never sees a signal."""
        from anveshak.api.routes.signals import signal_websocket

        ws = _make_ws()
        payload = {"sub": "admin-1", "role": "super-admin"}  # no org_id

        with patch("anveshak.api.auth.jwt.verify_token", return_value=payload):
            await signal_websocket(ws, "session-1", token="fake.jwt")

        ws.accept.assert_not_called()
        ws.close.assert_called_once_with(code=4003)

    @pytest.mark.asyncio
    async def test_analyst_with_org_id_accepted(self):
        """Normal analyst with org_id → accepted."""
        from anveshak.api.routes.signals import signal_websocket

        ws = _make_ws()
        payload = {"sub": "user-1", "role": "analyst", "org_id": "org-1"}

        with (
            patch("anveshak.api.auth.jwt.verify_token", return_value=payload) as _,
            patch("anveshak.api.db.pool.get_pool", return_value=None),
        ):
            ws.send_json = AsyncMock(side_effect=Exception("break loop"))
            try:
                await signal_websocket(ws, "session-1", token="fake.jwt")
            except Exception:
                pass

        ws.accept.assert_called_once()
