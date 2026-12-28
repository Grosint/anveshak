"""A signal is read and changed only by its own organisation.

GET /signals/{id}, acknowledge, dismiss and GET /signals?topic_id= took a
signal or topic id from any organisation's caller and answered with, or
changed, another organisation's signal. Each now checks access through the
signal's topic before touching it, and answers 404 to a foreign caller, the
same as for a signal that does not exist.

pytest.mark.unit: mocks the DB modules, no external dependencies.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

pytestmark = pytest.mark.unit

ROUTES = "services.api.anveshak.api.routes.signals"
FOREIGN_USER = {"sub": "user-b", "role": "analyst", "org_id": "org-b"}
OWN_USER = {"sub": "user-a", "role": "analyst", "org_id": "org-a"}


def _not_found(*_args, **_kwargs):
    raise HTTPException(status_code=404, detail="Topic not found")


def _request() -> MagicMock:
    request = MagicMock()
    request.client.host = "127.0.0.1"
    return request


async def _call(route: str, user: dict, db: AsyncMock):
    from services.api.anveshak.api.routes import signals as routes

    if route == "get":
        return await routes.get_signal("sig-a", db=db, user=user)
    if route == "acknowledge":
        return await routes.acknowledge_signal("sig-a", _request(), db=db, user=user)
    if route == "dismiss":
        return await routes.dismiss_signal("sig-a", _request(), db=db, user=user)
    if route == "connections":
        return await routes.get_signal_connections("sig-a", db=db, user=user)
    raise AssertionError(route)


SIGNAL_ROUTES = ["get", "acknowledge", "dismiss", "connections"]


@pytest.mark.asyncio
@pytest.mark.parametrize("route", SIGNAL_ROUTES)
async def test_foreign_org_gets_404_and_touches_nothing(route: str) -> None:
    db = AsyncMock()
    with (
        patch(f"{ROUTES}.signals_db") as signals_db,
        patch(f"{ROUTES}.topics_db.verify_topic_access", AsyncMock(side_effect=_not_found)),
        patch(f"{ROUTES}.audit_db.log_action", AsyncMock()) as log_action,
    ):
        signals_db.get_signal_topic_id = AsyncMock(return_value="topic-a")
        signals_db.get_signal = AsyncMock(return_value={"id": "sig-a"})
        signals_db.acknowledge_signal = AsyncMock(return_value={"id": "sig-a"})
        signals_db.dismiss_signal = AsyncMock(return_value={"id": "sig-a"})
        signals_db.get_signal_connections = AsyncMock(return_value={})

        with pytest.raises(HTTPException) as exc:
            await _call(route, FOREIGN_USER, db)

    assert exc.value.status_code == 404
    assert exc.value.detail == "Signal not found"
    signals_db.get_signal.assert_not_awaited()
    signals_db.acknowledge_signal.assert_not_awaited()
    signals_db.dismiss_signal.assert_not_awaited()
    signals_db.get_signal_connections.assert_not_awaited()
    log_action.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("route", SIGNAL_ROUTES)
async def test_unknown_signal_gets_404(route: str) -> None:
    db = AsyncMock()
    with (
        patch(f"{ROUTES}.signals_db") as signals_db,
        patch(f"{ROUTES}.topics_db.verify_topic_access", AsyncMock()) as verify,
    ):
        signals_db.get_signal_topic_id = AsyncMock(return_value=None)

        with pytest.raises(HTTPException) as exc:
            await _call(route, OWN_USER, db)

    assert exc.value.status_code == 404
    verify.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("route", SIGNAL_ROUTES)
async def test_own_org_checks_the_signals_topic_then_proceeds(route: str) -> None:
    db = AsyncMock()
    with (
        patch(f"{ROUTES}.signals_db") as signals_db,
        patch(f"{ROUTES}.topics_db.verify_topic_access", AsyncMock()) as verify,
        patch(f"{ROUTES}.audit_db.log_action", AsyncMock()),
    ):
        signals_db.get_signal_topic_id = AsyncMock(return_value="topic-a")
        signals_db.get_signal = AsyncMock(return_value={"id": "sig-a"})
        signals_db.acknowledge_signal = AsyncMock(return_value={"id": "sig-a"})
        signals_db.dismiss_signal = AsyncMock(return_value={"id": "sig-a"})
        signals_db.get_signal_connections = AsyncMock(return_value={"nodes": [], "edges": []})

        await _call(route, OWN_USER, db)

    verify.assert_awaited_once_with(db, "topic-a", OWN_USER)


@pytest.mark.asyncio
async def test_list_by_foreign_topic_gets_404() -> None:
    from services.api.anveshak.api.routes.signals import list_signals

    db = AsyncMock()
    with (
        patch(f"{ROUTES}.signals_db") as signals_db,
        patch(f"{ROUTES}.topics_db.verify_topic_access", AsyncMock(side_effect=_not_found)),
    ):
        signals_db.list_signals_by_topic = AsyncMock(return_value=([], 0))

        with pytest.raises(HTTPException) as exc:
            await list_signals(
                status="new",
                topic_id="topic-a",
                since=None,
                until=None,
                limit=50,
                offset=0,
                db=db,
                user=FOREIGN_USER,
            )

    assert exc.value.status_code == 404
    signals_db.list_signals_by_topic.assert_not_awaited()
