"""Situation list endpoint - issue #60. See ADR 0008.

A Situation is one developing story inside a Topic, assembled from every
Narrative Cluster bound to it. The list lives in the Topic workspace's
intelligence view beside the narrative cards it will eventually replace.
"""

from __future__ import annotations

import json
from typing import Any

import structlog
from anveshak.db import DBConnection
from anveshak.models import Labels, SituationNarrative, SituationSummary
from fastapi import APIRouter, Depends, HTTPException

from ..auth.rbac import get_user_org, is_super_admin, require_role
from ..db import situations as situations_db
from ..db import topics as topics_db
from ..db.pool import get_db

log = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/topics", tags=["situations"])


def _json(raw: Any) -> Any:
    """JSON arrives as a string on a pool without the JSON codec."""
    return json.loads(raw) if isinstance(raw, str) else raw


@router.get("/{topic_id}/situations", response_model=list[SituationSummary])
async def list_situations(
    topic_id: str,
    db: DBConnection = Depends(get_db),
    user: dict = Depends(require_role("analyst", "admin", "viewer")),
) -> list[SituationSummary]:
    """A Topic's live Situations, broadest first.

    Unnamed Situations come back with name null. The list never borrows a
    cluster label in its place, because cluster labels change every pass.
    """
    await topics_db.verify_topic_access(db, topic_id, user)

    # The SQL filters on the caller's organisation, not the Topic's, so it is
    # a second check rather than a restatement of the first. Only a
    # super-admin, who belongs to no single organisation, reads as the Topic's.
    org_id = get_user_org(user)
    if is_super_admin(user):
        org_row = await db.fetchrow(topics_db.SQL_GET_TOPIC_ORG, topic_id)
        if org_row is None:
            raise HTTPException(status_code=404, detail="Topic not found")
        org_id = org_row["org_id"]
    if org_id is None:
        raise HTTPException(status_code=404, detail="Topic not found")

    rows = await situations_db.list_situations(db, topic_id, org_id=org_id)
    return [
        SituationSummary(
            id=row["id"],
            topic_id=row["topic_id"],
            name=row["name"],
            named_at=row["named_at"],
            cluster_count=row["cluster_count"],
            independent_source_count=row["independent_source_count"],
            created_at=row["created_at"],
            narratives=[SituationNarrative(**n) for n in _json(row["narratives"]) or []],
            labels=Labels.model_validate(_json(row["labels"])),
        )
        for row in rows
    ]
