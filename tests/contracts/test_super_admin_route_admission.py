"""No route that reads one organisation's data admits the super-admin.

Issue #82 decided that the super-admin administers the platform and reads no
organisation's data, and issue #86 closed the API paths that still did. The
super-admin carries no org_id, so a route that admits it either reads every
organisation's rows or has to special-case it. Both are the trap this test
closes: adding "super-admin" to one route's require_role() must fail here
unless the route is declared platform administration below, with a reason.

The test walks the dependency tree of every route the API serves, so it sees
require_role() wherever it is declared: on the handler, on the router, or
nested inside another dependency. A route that depends on get_current_user()
without any require_role() admits every role, the super-admin included.

Deny by default: a new route that admits the super-admin fails until it is
added to PLATFORM_ROUTES.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute, APIWebSocketRoute

pytestmark = pytest.mark.contract

SUPER_ADMIN = "super-admin"

# (method, path) -> why the super-admin may call it. Each of these reads or
# changes the platform's own records, never an organisation's intelligence.
PLATFORM_ROUTES: dict[tuple[str, str], str] = {
    ("GET", "/api/v1/organizations"): "lists the organisations it administers",
    ("POST", "/api/v1/organizations"): "creates an organisation",
    ("GET", "/api/v1/organizations/{org_id}"): "reads one organisation's settings",
    ("PATCH", "/api/v1/organizations/{org_id}"): "changes one organisation's settings",
    ("GET", "/api/v1/users"): "lists the accounts it administers",
    ("POST", "/api/v1/users"): "creates an account in a named organisation",
    ("DELETE", "/api/v1/users/{user_id}"): "deletes an account",
    ("PATCH", "/api/v1/users/{user_id}/role"): "changes an account's role",
    ("GET", "/api/v1/auth/me"): "reads its own token",
    ("POST", "/api/v1/auth/logout"): "revokes its own token",
}


# A websocket handler authenticates inside itself, from a query-param token,
# so the dependency walk cannot see it. Each one is listed with how it refuses
# a token with no org_id, and a new one fails until it is reviewed and added.
SELF_CHECKED_WEBSOCKETS: dict[str, str] = {
    "/api/v1/signals/ws/{analyst_session_id}": "closes with 4003 when the token carries no org_id",
}


def _calls(dependant: Dependant) -> Iterator[object]:
    for dep in dependant.dependencies:
        yield dep.call
        yield from _calls(dep)


def _admits_super_admin(route: APIRoute) -> bool:
    from anveshak.api.auth.jwt import get_current_user
    from anveshak.api.auth.rbac import RoleGuard

    calls = list(_calls(route.dependant))
    role_sets = [call.allowed_roles for call in calls if isinstance(call, RoleGuard)]
    if role_sets:
        # Every require_role() on the path must let the role through.
        return all(SUPER_ADMIN in roles for roles in role_sets)
    return get_current_user in calls


def _routes() -> list[APIRoute]:
    from anveshak.api.main import app

    return [route for route in app.routes if isinstance(route, APIRoute)]


def _admitting() -> set[tuple[str, str]]:
    return {
        (method, route.path)
        for route in _routes()
        if _admits_super_admin(route)
        for method in route.methods
    }


def test_require_role_exposes_the_roles_it_admits() -> None:
    """The walk below reads allowed_roles; without it every route looks open."""
    from anveshak.api.auth.rbac import require_role

    assert require_role("analyst", "admin").allowed_roles == frozenset({"analyst", "admin"})


def test_no_organisation_scoped_route_admits_the_super_admin() -> None:
    leaking = sorted(_admitting() - PLATFORM_ROUTES.keys())

    assert not leaking, (
        "These routes admit the super-admin, which belongs to no organisation "
        "and reads no organisation's data (issues #82, #86). Remove "
        "'super-admin' from their require_role(), or, if the route only "
        f"administers the platform, add it to PLATFORM_ROUTES with a reason: {leaking}"
    )


def test_every_platform_route_still_exists_and_admits_the_super_admin() -> None:
    stale = sorted(PLATFORM_ROUTES.keys() - _admitting())

    assert not stale, f"PLATFORM_ROUTES lists routes the super-admin cannot call: {stale}"


def test_every_websocket_refuses_a_token_with_no_organisation() -> None:
    from anveshak.api.main import app

    sockets = {route.path for route in app.routes if isinstance(route, APIWebSocketRoute)}

    assert sockets == SELF_CHECKED_WEBSOCKETS.keys(), (
        "A websocket route was added or removed. Check it refuses a token with "
        f"no org_id and update SELF_CHECKED_WEBSOCKETS: {sorted(sockets)}"
    )


def test_the_list_routes_from_issue_86_refuse_the_super_admin() -> None:
    admitting = _admitting()

    assert ("GET", "/api/v1/topics") not in admitting
    assert ("GET", "/api/v1/sources") not in admitting
