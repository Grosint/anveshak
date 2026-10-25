"""Route tests for /api/v1/users - who may list, create, change and delete whom.

Issue #85: an organisation admin saw every user on the platform, the
super-admin included, and could delete or demote any of them, itself too.

pytest.mark.unit - the repository is mocked, no database.
"""

from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import AsyncMock

import asyncpg
import pytest
from anveshak.api.auth.jwt import get_current_user
from anveshak.api.db.pool import get_db
from anveshak.api.routes import users as users_route
from fastapi import FastAPI
from fastapi.testclient import TestClient

pytestmark = pytest.mark.unit

ORG_A = "org-a"
ORG_B = "org-b"

ADMIN_A = {"sub": "admin-a", "role": "admin", "org_id": ORG_A}
SUPER = {"sub": "super-1", "role": "super-admin", "org_id": None}

ROWS = {
    "admin-a": {"id": "admin-a", "role": "admin", "org_id": ORG_A},
    "analyst-a": {"id": "analyst-a", "role": "analyst", "org_id": ORG_A},
    "analyst-b": {"id": "analyst-b", "role": "analyst", "org_id": ORG_B},
    "super-1": {"id": "super-1", "role": "super-admin", "org_id": None},
    "super-2": {"id": "super-2", "role": "super-admin", "org_id": None},
}


@pytest.fixture
def repo(monkeypatch: pytest.MonkeyPatch) -> dict[str, AsyncMock]:
    mocks = {
        "list_users": AsyncMock(return_value=[]),
        "list_users_by_org": AsyncMock(return_value=[]),
        "get_user": AsyncMock(side_effect=lambda _db, user_id: ROWS.get(user_id)),
        "create_user": AsyncMock(return_value="new-user"),
        "delete_user": AsyncMock(return_value=True),
        "update_user_role": AsyncMock(return_value=True),
    }
    for name, mock in mocks.items():
        monkeypatch.setattr(users_route.users_db, name, mock)
    mocks["log_action"] = AsyncMock()
    monkeypatch.setattr(users_route.audit_db, "log_action", mocks["log_action"])
    return mocks


def _client(caller: dict) -> Iterator[TestClient]:
    app = FastAPI()
    app.include_router(users_route.router)

    async def _db() -> object:
        return object()

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user] = lambda: caller
    with TestClient(app) as client:
        yield client


@pytest.fixture
def as_admin() -> Iterator[TestClient]:
    yield from _client(ADMIN_A)


@pytest.fixture
def as_super() -> Iterator[TestClient]:
    yield from _client(SUPER)


class TestListUsers:
    def test_org_admin_sees_only_its_own_organisation(self, as_admin, repo):
        resp = as_admin.get("/api/v1/users")
        assert resp.status_code == 200
        repo["list_users_by_org"].assert_awaited_once()
        assert repo["list_users_by_org"].await_args.args[1] == ORG_A
        repo["list_users"].assert_not_awaited()

    def test_super_admin_sees_every_user(self, as_super, repo):
        resp = as_super.get("/api/v1/users")
        assert resp.status_code == 200
        repo["list_users"].assert_awaited_once()


class TestCreateUser:
    def test_org_admin_cannot_create_into_another_organisation(self, as_admin, repo):
        resp = as_admin.post(
            "/api/v1/users",
            json={"username": "x", "password": "password1", "role": "analyst", "org_id": ORG_B},
        )
        assert resp.status_code == 403
        repo["create_user"].assert_not_awaited()

    def test_org_admin_creates_into_its_own_organisation(self, as_admin, repo):
        resp = as_admin.post(
            "/api/v1/users",
            json={"username": "x", "password": "password1", "role": "analyst"},
        )
        assert resp.status_code == 201
        assert repo["create_user"].await_args.kwargs["org_id"] == ORG_A

    def test_super_admin_chooses_the_organisation(self, as_super, repo):
        resp = as_super.post(
            "/api/v1/users",
            json={"username": "x", "password": "password1", "role": "analyst", "org_id": ORG_B},
        )
        assert resp.status_code == 201
        assert repo["create_user"].await_args.kwargs["org_id"] == ORG_B

    def test_super_admin_must_name_an_organisation(self, as_super, repo):
        resp = as_super.post(
            "/api/v1/users",
            json={"username": "x", "password": "password1", "role": "analyst"},
        )
        assert resp.status_code == 422
        repo["create_user"].assert_not_awaited()

    def test_unknown_organisation_is_404_not_500(self, as_super, repo):
        repo["create_user"].side_effect = asyncpg.ForeignKeyViolationError("fk")
        resp = as_super.post(
            "/api/v1/users",
            json={"username": "x", "password": "password1", "role": "analyst", "org_id": "nope"},
        )
        assert resp.status_code == 404
        assert "Organization" in resp.json()["detail"]


class TestDeleteUser:
    def test_cannot_delete_own_account(self, as_admin, repo):
        resp = as_admin.delete("/api/v1/users/admin-a")
        assert resp.status_code == 403
        assert "own account" in resp.json()["detail"]
        repo["delete_user"].assert_not_awaited()

    def test_super_admin_cannot_delete_own_account(self, as_super, repo):
        resp = as_super.delete("/api/v1/users/super-1")
        assert resp.status_code == 403
        repo["delete_user"].assert_not_awaited()

    def test_org_admin_cannot_delete_a_super_admin(self, as_admin, repo):
        resp = as_admin.delete("/api/v1/users/super-1")
        assert resp.status_code == 404
        repo["delete_user"].assert_not_awaited()

    def test_super_admin_cannot_delete_another_super_admin(self, as_super, repo):
        resp = as_super.delete("/api/v1/users/super-2")
        assert resp.status_code == 403
        assert "super-admin" in resp.json()["detail"]
        repo["delete_user"].assert_not_awaited()

    def test_org_admin_cannot_see_another_organisations_user(self, as_admin, repo):
        resp = as_admin.delete("/api/v1/users/analyst-b")
        assert resp.status_code == 404
        repo["delete_user"].assert_not_awaited()

    def test_unknown_user_is_404(self, as_admin, repo):
        resp = as_admin.delete("/api/v1/users/nobody")
        assert resp.status_code == 404

    def test_org_admin_deletes_a_user_in_its_organisation(self, as_admin, repo):
        resp = as_admin.delete("/api/v1/users/analyst-a")
        assert resp.status_code == 200
        repo["delete_user"].assert_awaited_once()

    def test_super_admin_deletes_a_user_in_any_organisation(self, as_super, repo):
        resp = as_super.delete("/api/v1/users/analyst-b")
        assert resp.status_code == 200
        repo["delete_user"].assert_awaited_once()


class TestUpdateRole:
    def test_cannot_change_own_role(self, as_admin, repo):
        resp = as_admin.patch("/api/v1/users/admin-a/role", json={"role": "viewer"})
        assert resp.status_code == 403
        assert "own account" in resp.json()["detail"]
        repo["update_user_role"].assert_not_awaited()

    def test_super_admin_role_cannot_be_changed(self, as_super, repo):
        resp = as_super.patch("/api/v1/users/super-2/role", json={"role": "viewer"})
        assert resp.status_code == 403
        repo["update_user_role"].assert_not_awaited()

    def test_org_admin_cannot_change_another_organisations_user(self, as_admin, repo):
        resp = as_admin.patch("/api/v1/users/analyst-b/role", json={"role": "admin"})
        assert resp.status_code == 404
        repo["update_user_role"].assert_not_awaited()

    def test_unknown_user_is_404(self, as_super, repo):
        resp = as_super.patch("/api/v1/users/nobody/role", json={"role": "admin"})
        assert resp.status_code == 404
        repo["update_user_role"].assert_not_awaited()

    def test_org_admin_changes_a_user_in_its_organisation(self, as_admin, repo):
        resp = as_admin.patch("/api/v1/users/analyst-a/role", json={"role": "admin"})
        assert resp.status_code == 200
        repo["update_user_role"].assert_awaited_once()
        assert repo["update_user_role"].await_args.args[1:] == ("analyst-a", "admin")

    def test_audit_records_the_old_role(self, as_admin, repo):
        as_admin.patch("/api/v1/users/analyst-a/role", json={"role": "admin"})
        details = repo["log_action"].await_args.args[5]
        assert details == {"old_role": "analyst", "new_role": "admin"}

    def test_user_gone_before_the_update_is_404(self, as_admin, repo):
        repo["update_user_role"].return_value = False
        resp = as_admin.patch("/api/v1/users/analyst-a/role", json={"role": "admin"})
        assert resp.status_code == 404
        repo["log_action"].assert_not_awaited()

    def test_role_cannot_be_raised_to_super_admin(self, as_super, repo):
        resp = as_super.patch("/api/v1/users/analyst-a/role", json={"role": "super-admin"})
        assert resp.status_code == 422
        repo["update_user_role"].assert_not_awaited()


class TestGetUserRepository:
    @pytest.mark.asyncio
    async def test_get_user_returns_row_or_none(self):
        from anveshak.api.db.users import get_user

        conn = AsyncMock()
        conn.fetchrow = AsyncMock(return_value={"id": "u1", "role": "admin", "org_id": ORG_A})
        assert await get_user(conn, "u1") == {"id": "u1", "role": "admin", "org_id": ORG_A}

        conn.fetchrow = AsyncMock(return_value=None)
        assert await get_user(conn, "u1") is None

    @pytest.mark.asyncio
    async def test_update_user_role_reports_whether_a_row_changed(self):
        from anveshak.api.db.users import update_user_role

        conn = AsyncMock()
        conn.execute = AsyncMock(return_value="UPDATE 1")
        assert await update_user_role(conn, "u1", "admin") is True
        conn.execute = AsyncMock(return_value="UPDATE 0")
        assert await update_user_role(conn, "u1", "admin") is False
