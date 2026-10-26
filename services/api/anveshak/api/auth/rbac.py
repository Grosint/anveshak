"""Role-based access control for Anveshak API.

Provides require_role() — a FastAPI dependency factory that enforces
role-based authorization on route handlers.

Usage:
    @router.post("/admin-action")
    async def admin_action(user=Depends(require_role("admin"))):
        ...

    @router.get("/read")
    async def read_data(user=Depends(require_role("viewer", "analyst", "admin"))):
        ...
"""

from __future__ import annotations

from fastapi import Depends, HTTPException, status

from .jwt import get_current_user


def get_user_org(user: dict) -> str | None:
    """Extract org_id from the user dict (JWT payload). None when the token has none."""
    return user.get("org_id")


def is_super_admin(user: dict) -> bool:
    """Check if the user has the super-admin role."""
    return user.get("role") == "super-admin"


def require_org_context(user: dict) -> str:
    """Return org_id or raise 400 if missing.

    The super-admin carries no org_id, so it reaches no route that calls this
    (issue #86).
    """
    org_id = user.get("org_id")
    if not org_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Organization context required",
        )
    return org_id


class RoleGuard:
    """FastAPI dependency that admits a user whose role is one of allowed_roles.

    A class rather than a closure so the roles stay readable after the route
    is built: tests/contracts/test_super_admin_route_admission.py walks every
    route to find the ones that admit the super-admin.
    """

    def __init__(self, *allowed_roles: str) -> None:
        self._roles = allowed_roles
        self.allowed_roles = frozenset(allowed_roles)

    async def __call__(self, user: dict = Depends(get_current_user)) -> dict:
        if user.get("role", "") not in self.allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Insufficient permissions. Required role: {', '.join(self._roles)}",
            )
        return user


def require_role(*allowed_roles: str) -> RoleGuard:
    """Return a FastAPI dependency that enforces role membership.

    Args:
        *allowed_roles: One or more role strings. User must have one of these.

    Returns:
        Async dependency that returns the user dict if authorized, raises 403 otherwise.
    """
    return RoleGuard(*allowed_roles)
