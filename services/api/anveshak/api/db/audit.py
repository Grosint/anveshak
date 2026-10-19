"""Audit trail repository — log and retrieve user actions.

Every mutating API operation (create, update, delete) should call log_action()
to record who did what, when, and from where. Defence/LEA requirement:
"who saw what when" is not optional.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any, Optional

from anveshak.db import DBConnection

# ---------------------------------------------------------------------------
# SQL constants
# ---------------------------------------------------------------------------

# details and labels are JSON text cast with ::text::jsonb. Bound straight to
# a jsonb parameter on the API's pool, whose jsonb codec encodes again, the
# text is stored as a JSON string rather than an object.
SQL_INSERT_AUDIT = """
    INSERT INTO audit_trail (
        id, user_id, action, resource_type, resource_id,
        details, ip_address, created_at, labels
    ) VALUES ($1, $2, $3, $4, $5, $6::text::jsonb, $7, $8, $9::text::jsonb)
"""

SQL_GET_AUDIT_TRAIL = """
    SELECT at.id, at.user_id, u.username, at.action, at.resource_type,
           at.resource_id, at.details, at.ip_address, at.created_at,
           COUNT(*) OVER() AS total
    FROM audit_trail at
    LEFT JOIN users u ON u.id = at.user_id
    WHERE at.resource_type = $1
    ORDER BY at.created_at DESC
    LIMIT $2 OFFSET $3
"""

SQL_GET_AUDIT_TRAIL_ALL = """
    SELECT at.id, at.user_id, u.username, at.action, at.resource_type,
           at.resource_id, at.details, at.ip_address, at.created_at,
           COUNT(*) OVER() AS total
    FROM audit_trail at
    LEFT JOIN users u ON u.id = at.user_id
    ORDER BY at.created_at DESC
    LIMIT $1 OFFSET $2
"""

SQL_GET_AUDIT_TRAIL_BY_RESOURCE = """
    SELECT at.id, at.user_id, u.username, at.action, at.resource_type,
           at.resource_id, at.details, at.ip_address, at.created_at,
           COUNT(*) OVER() AS total
    FROM audit_trail at
    LEFT JOIN users u ON u.id = at.user_id
    WHERE at.resource_type = $1 AND at.resource_id = $2
    ORDER BY at.created_at DESC
    LIMIT $3 OFFSET $4
"""

SQL_GET_AUDIT_TRAIL_BY_RESOURCE_ID = """
    SELECT at.id, at.user_id, u.username, at.action, at.resource_type,
           at.resource_id, at.details, at.ip_address, at.created_at,
           COUNT(*) OVER() AS total
    FROM audit_trail at
    LEFT JOIN users u ON u.id = at.user_id
    WHERE at.resource_id = $1
    ORDER BY at.created_at DESC
    LIMIT $2 OFFSET $3
"""

_LABELS_JSON = '{"classification":"OPEN","domain":"audit","owner_org":"anveshak"}'

# ---------------------------------------------------------------------------
# Repository functions
# ---------------------------------------------------------------------------


async def log_action(
    conn: DBConnection,
    user_id: str,
    action: str,
    resource_type: str,
    resource_id: str,
    details: dict[str, Any] | None = None,
    ip_address: str = "",
) -> None:
    """Insert an audit trail entry."""
    await conn.execute(
        SQL_INSERT_AUDIT,
        str(uuid.uuid4()),
        user_id,
        action,
        resource_type,
        resource_id,
        json.dumps(details or {}),
        ip_address,
        datetime.now(UTC),
        _LABELS_JSON,
    )


async def get_audit_trail(
    conn: DBConnection,
    resource_type: Optional[str] = None,
    resource_id: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    """Retrieve audit trail entries, optionally filtered by resource_type and resource_id.

    Returns (items, total) where total is the unfiltered count matching the WHERE clause.
    """
    if resource_type and resource_id:
        rows = await conn.fetch(
            SQL_GET_AUDIT_TRAIL_BY_RESOURCE, resource_type, resource_id, limit, offset
        )
    elif resource_id:
        rows = await conn.fetch(SQL_GET_AUDIT_TRAIL_BY_RESOURCE_ID, resource_id, limit, offset)
    elif resource_type:
        rows = await conn.fetch(SQL_GET_AUDIT_TRAIL, resource_type, limit, offset)
    else:
        rows = await conn.fetch(SQL_GET_AUDIT_TRAIL_ALL, limit, offset)
    total = rows[0]["total"] if rows else 0
    items = [{k: v for k, v in dict(r).items() if k != "total"} for r in rows]
    return items, total
