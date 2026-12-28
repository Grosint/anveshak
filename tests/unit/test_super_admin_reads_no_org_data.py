"""The API refuses a caller with no organisation instead of waving it through.

Issue #86: the super-admin carries no org_id, and the access checks and
signal routes used to treat that as "every organisation". They now treat it
as "no organisation", so a token without an org_id reads nothing, whatever
its role.

pytest.mark.unit - the repository is mocked, no database.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest
from anveshak.api.auth.jwt import get_current_user
from anveshak.api.db import signals as signals_db
from anveshak.api.db.pool import get_db
from anveshak.api.db.sources import verify_source_access
from anveshak.api.db.topics import verify_topic_access
from anveshak.api.db.trackers import verify_tracker_access
from anveshak.api.routes import situations as situations_route
from anveshak.api.routes import sources as sources_route
from anveshak.api.routes import templates as templates_route
from anveshak.api.routes import topics as topics_route
from anveshak.api.routes.signals import daily_signal_counts, list_signals
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

pytestmark = pytest.mark.unit

SUPER = {"sub": "super-1", "role": "super-admin", "org_id": None}
# A broken token: an organisation role with no organisation. It must be
# refused the same way, so the check keys on org_id rather than on the role.
ORPHAN = {"sub": "orphan-1", "role": "analyst", "org_id": None}
NO_ORG = [pytest.param(SUPER, id="super-admin"), pytest.param(ORPHAN, id="analyst-no-org")]

SINCE = datetime(2026, 6, 1, tzinfo=UTC)
UNTIL = datetime(2026, 6, 15, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Access checks: no early return, no database read
# ---------------------------------------------------------------------------

AccessCheck = Callable[[AsyncMock, str, dict], Awaitable[None]]
CHECKS = [
    pytest.param(verify_topic_access, id="topic"),
    pytest.param(verify_source_access, id="source"),
    pytest.param(verify_tracker_access, id="tracker"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("check", CHECKS)
@pytest.mark.parametrize("user", NO_ORG)
async def test_access_check_refuses_a_caller_with_no_organisation(
    check: AccessCheck, user: dict
) -> None:
    conn = AsyncMock()

    with pytest.raises(HTTPException) as exc_info:
        await check(conn, "any-id", user)

    # 404, the same answer a foreign or missing row gets, so nothing leaks.
    assert exc_info.value.status_code == 404
    conn.fetchrow.assert_not_awaited()
    conn.fetchval.assert_not_awaited()


# ---------------------------------------------------------------------------
# HTTP: the routes the super-admin used to read every organisation through
# ---------------------------------------------------------------------------


def _client(caller: dict) -> TestClient:
    app = FastAPI()
    for module in (topics_route, sources_route, templates_route):
        app.include_router(module.router)

    async def _db() -> object:
        return AsyncMock()

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user] = lambda: caller
    return TestClient(app)


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/topics",
        "/api/v1/sources",
        "/api/v1/sources?credibility_below=100",
        "/api/v1/templates",
        "/api/v1/templates/tpl-1",
        "/api/v1/topics/topic-1/templates",
    ],
)
def test_super_admin_is_refused_organisation_reads(path: str) -> None:
    response = _client(SUPER).get(path)

    assert response.status_code == 403


# ---------------------------------------------------------------------------
# Signals: no unscoped branch left for a caller with no organisation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("user", NO_ORG)
async def test_time_ranged_signals_need_an_organisation(user: dict) -> None:
    with patch("anveshak.api.routes.signals.signals_db") as repo:
        with pytest.raises(HTTPException) as exc_info:
            await list_signals(
                status="new",
                topic_id=None,
                since=SINCE,
                until=UNTIL,
                limit=50,
                offset=0,
                db=AsyncMock(),
                user=user,
            )

    assert exc_info.value.status_code == 400
    repo.list_signals_filtered.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("user", NO_ORG)
async def test_signal_list_needs_an_organisation(user: dict) -> None:
    with patch("anveshak.api.routes.signals.signals_db") as repo:
        with pytest.raises(HTTPException) as exc_info:
            await list_signals(
                status="new",
                topic_id=None,
                since=None,
                until=None,
                limit=50,
                offset=0,
                db=AsyncMock(),
                user=user,
            )

    assert exc_info.value.status_code == 400
    repo.list_signals_by_topic.assert_not_called()
    repo.list_signals_by_org.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("user", NO_ORG)
async def test_daily_signal_counts_need_an_organisation(user: dict) -> None:
    with patch("anveshak.api.routes.signals.signals_db") as repo:
        with pytest.raises(HTTPException) as exc_info:
            await daily_signal_counts(
                status="new", since=SINCE, until=UNTIL, db=AsyncMock(), user=user
            )

    assert exc_info.value.status_code == 400
    repo.daily_signal_counts.assert_not_called()


@pytest.mark.asyncio
async def test_time_ranged_signals_for_a_topic_check_the_topic_first() -> None:
    """A topic_id from another organisation answers 404, not its signals.

    The time-ranged branch filtered on topic_id alone and never checked the
    topic belonged to the caller, so any analyst could read any organisation's
    signals by passing since= and a foreign topic_id.
    """
    analyst = {"sub": "u1", "role": "analyst", "org_id": "org-a"}
    refused = HTTPException(status_code=404, detail="Topic not found")
    with (
        patch("anveshak.api.routes.signals.signals_db") as repo,
        patch(
            "anveshak.api.routes.signals.topics_db.verify_topic_access",
            AsyncMock(side_effect=refused),
        ),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await list_signals(
                status="new",
                topic_id="foreign-topic",
                since=SINCE,
                until=UNTIL,
                limit=50,
                offset=0,
                db=AsyncMock(),
                user=analyst,
            )

    assert exc_info.value.status_code == 404
    repo.list_signals_filtered.assert_not_called()


def test_signal_repository_has_no_unscoped_queries() -> None:
    assert not hasattr(signals_db, "SQL_LIST_SIGNALS")
    assert not hasattr(signals_db, "SQL_LIST_SIGNALS_SINCE")
    assert not hasattr(signals_db, "SQL_DAILY_COUNTS")


@pytest.mark.asyncio
async def test_signal_repository_requires_an_organisation() -> None:
    conn = AsyncMock()

    with pytest.raises(TypeError):
        await signals_db.list_signals_filtered(conn, "new", SINCE, UNTIL)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        await signals_db.daily_signal_counts(conn, "new", SINCE, UNTIL)  # type: ignore[call-arg]


# ---------------------------------------------------------------------------
# Situations: the caller's organisation, never the topic's
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("user", NO_ORG)
async def test_situation_org_refuses_a_caller_with_no_organisation(user: dict) -> None:
    db = AsyncMock()

    with pytest.raises(HTTPException) as exc_info:
        await situations_route._caller_org(db, "topic-1", user)

    assert exc_info.value.status_code == 404
    db.fetchrow.assert_not_awaited()


# ---------------------------------------------------------------------------
# The unscoped list functions are gone, so nothing can call them by mistake
# ---------------------------------------------------------------------------


def test_unscoped_list_functions_are_gone() -> None:
    from anveshak.api.db import sources as sources_db
    from anveshak.api.db import topics as topics_db

    assert not hasattr(topics_db, "list_topics")
    assert not hasattr(sources_db, "list_sources")
    assert not hasattr(sources_db, "list_sources_below")


# ---------------------------------------------------------------------------
# Templates: another organisation's custom template is not addressable by id
# ---------------------------------------------------------------------------


def test_template_lookup_is_scoped_to_the_callers_organisation() -> None:
    from anveshak.api.db.templates import SQL_GET_TEMPLATE

    assert "org_id is null or org_id = $2" in " ".join(SQL_GET_TEMPLATE.lower().split())


@pytest.mark.asyncio
async def test_template_routes_pass_the_callers_organisation() -> None:
    analyst = {"sub": "u1", "role": "analyst", "org_id": "org-a"}
    db = AsyncMock()
    with (
        patch.object(
            templates_route.tpl_db, "get_template", AsyncMock(return_value={"id": "t"})
        ) as get,
        patch.object(templates_route.tpl_db, "link_template", AsyncMock()),
        patch.object(templates_route.topics_db, "verify_topic_access", AsyncMock()),
    ):
        await templates_route.get_template("tpl-1", db=db, user=analyst)
        await templates_route.link_template("topic-1", "tpl-1", db=db, user=analyst)

    assert [c.kwargs["org_id"] for c in get.await_args_list] == ["org-a", "org-a"]
