"""User management endpoints - CRUD for analysts and admins.

Who may act on whom (issue #85):

- An organisation admin sees and manages the users of its own organisation
  only. A user anywhere else answers 404, as if it did not exist.
- The super-admin sees and manages the users of every organisation.
- Nobody deletes or changes the role of their own account here, so an admin
  cannot lock the organisation out of its last administrator by accident.
- A super-admin account is never deleted or demoted through this API. No
  route grants the role, so a demotion could not be undone from the UI.
"""

from __future__ import annotations

from typing import Literal, Optional

import asyncpg
from anveshak.db import DBConnection
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict

from ..auth.rbac import is_super_admin, require_org_context, require_role
from ..db import audit as audit_db
from ..db import users as users_db
from ..db.pool import get_db

router = APIRouter(prefix="/api/v1/users", tags=["users"])


class CreateUserRequest(BaseModel):
    model_config = ConfigDict(strict=True)
    username: str
    password: str
    role: Literal["viewer", "analyst", "admin"] = "analyst"
    org_id: Optional[str] = None  # super-admin sets this; org-admin inherits own org


class UpdateRoleRequest(BaseModel):
    model_config = ConfigDict(strict=True)
    role: Literal["viewer", "analyst", "admin"]


async def _managed_user(db: DBConnection, caller: dict, user_id: str) -> dict:
    """Return the user the caller may delete or re-role, or raise.

    404 for a user outside the caller's reach, so an organisation admin learns
    nothing about other organisations. 403 for a user the caller can see but
    may not touch.
    """
    target = await users_db.get_user(db, user_id)
    if target is None or (
        not is_super_admin(caller) and target.get("org_id") != require_org_context(caller)
    ):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    if target["id"] == caller.get("sub"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You cannot delete or change the role of your own account",
        )
    if is_super_admin(target):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="A super-admin account cannot be deleted or have its role changed",
        )
    return target


@router.get("")
async def list_users(
    db: DBConnection = Depends(get_db),
    caller: dict = Depends(require_role("admin", "super-admin")),
):
    """List users without password hashes: every user for the super-admin,
    the caller's own organisation for an organisation admin."""
    if is_super_admin(caller):
        return await users_db.list_users(db)
    return await users_db.list_users_by_org(db, require_org_context(caller))


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_user(
    req: CreateUserRequest,
    request: Request,
    db: DBConnection = Depends(get_db),
    caller: dict = Depends(require_role("admin", "super-admin")),
):
    """Create a new user (admin/super-admin)."""
    # Super-admin names the org, an org admin only ever uses its own. A user
    # with no org would share every org-less row, and fail every org check.
    if is_super_admin(caller):
        if not req.org_id:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="org_id is required when a super-admin creates a user",
            )
        org_id = req.org_id
    else:
        org_id = require_org_context(caller)
        if req.org_id and req.org_id != org_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="An organisation admin can only create users in its own organisation",
            )
    try:
        user_id = await users_db.create_user(
            db, req.username, req.password, req.role, org_id=org_id
        )
    except asyncpg.UniqueViolationError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Username '{req.username}' already exists",
        )
    except asyncpg.ForeignKeyViolationError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Organization '{org_id}' not found",
        )
    await audit_db.log_action(
        db,
        caller["sub"],
        "user.create",
        "user",
        user_id,
        {"username": req.username, "role": req.role},
        request.client.host if request.client else "",
    )
    return {"user_id": user_id}


@router.delete("/{user_id}")
async def delete_user(
    user_id: str,
    request: Request,
    db: DBConnection = Depends(get_db),
    caller: dict = Depends(require_role("admin", "super-admin")),
):
    """Delete a user (admin/super-admin)."""
    await _managed_user(db, caller, user_id)
    deleted = await users_db.delete_user(db, user_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="User not found")
    await audit_db.log_action(
        db,
        caller["sub"],
        "user.delete",
        "user",
        user_id,
        ip_address=request.client.host if request.client else "",
    )
    return {"deleted": True}


@router.patch("/{user_id}/role")
async def update_role(
    user_id: str,
    req: UpdateRoleRequest,
    request: Request,
    db: DBConnection = Depends(get_db),
    caller: dict = Depends(require_role("admin", "super-admin")),
):
    """Update a user's role (admin/super-admin)."""
    target = await _managed_user(db, caller, user_id)
    if not await users_db.update_user_role(db, user_id, req.role):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    await audit_db.log_action(
        db,
        caller["sub"],
        "user.role_change",
        "user",
        user_id,
        {"old_role": target["role"], "new_role": req.role},
        request.client.host if request.client else "",
    )
    return {"user_id": user_id, "role": req.role}
