"""Situation endpoints - issues #60, #62. See ADR 0008.

A Situation is one developing story inside a Topic, assembled from every
Narrative Cluster bound to it. The list lives in the Topic workspace's
intelligence view beside the narrative cards it will eventually replace.

A Situation's name is chosen by the analyst worker, never here: an analyst
asking for a new name queues the naming job (rule 5) and the list shows the
result once the worker has stored it.
"""

from __future__ import annotations

import json
from typing import Any

import structlog
from anveshak.db import DBConnection
from anveshak.models import Labels, SituationFormerName, SituationNarrative, SituationSummary
from arq.connections import ArqRedis
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import TypeAdapter

from ..auth.rbac import get_user_org, is_super_admin, require_role
from ..db import situations as situations_db
from ..db import topics as topics_db
from ..db.pool import get_db

log = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/topics", tags=["situations"])


_FORMER_NAMES = TypeAdapter(list[SituationFormerName])


def _json(raw: Any) -> Any:
    """JSON arrives as a string on a pool without the JSON codec."""
    return json.loads(raw) if isinstance(raw, str) else raw


def _former_names(raw: str | None) -> list[SituationFormerName]:
    """name_history is stored oldest first; an analyst reads the latest first.

    Parsed from JSON text, so strict mode reads its timestamps as JSON would.
    """
    return list(reversed(_FORMER_NAMES.validate_json(raw or "[]")))


def get_arq_pool(request: Request) -> ArqRedis:
    """The ARQ pool opened in main.py's lifespan."""
    return request.app.state.arq_pool


async def _caller_org(db: DBConnection, topic_id: str, user: dict) -> str:
    """The organisation the Situation SQL filters on, after the access check.

    It is the caller's organisation, not the Topic's, so it is a second check
    rather than a restatement of the first. Only a super-admin, who belongs
    to no single organisation, reads as the Topic's.
    """
    await topics_db.verify_topic_access(db, topic_id, user)
    org_id = get_user_org(user)
    if is_super_admin(user):
        org_row = await db.fetchrow(topics_db.SQL_GET_TOPIC_ORG, topic_id)
        if org_row is None:
            raise HTTPException(status_code=404, detail="Topic not found")
        org_id = org_row["org_id"]
    if org_id is None:
        raise HTTPException(status_code=404, detail="Topic not found")
    return org_id


@router.get("/{topic_id}/situations", response_model=list[SituationSummary])
async def list_situations(
    topic_id: str,
    db: DBConnection = Depends(get_db),
    user: dict = Depends(require_role("analyst", "admin", "viewer")),
) -> list[SituationSummary]:
    """A Topic's live Situations, broadest first.

    Unnamed Situations come back with name null. The list never borrows a
    cluster label in its place, because cluster labels change every pass.
    former_names lists what a Situation used to be called, latest first.
    """
    org_id = await _caller_org(db, topic_id, user)
    rows = await situations_db.list_situations(db, topic_id, org_id=org_id)
    return [
        SituationSummary(
            id=row["id"],
            topic_id=row["topic_id"],
            name=row["name"],
            named_at=row["named_at"],
            former_names=_former_names(row["name_history"]),
            cluster_count=row["cluster_count"],
            independent_source_count=row["independent_source_count"],
            created_at=row["created_at"],
            narratives=[SituationNarrative(**n) for n in _json(row["narratives"]) or []],
            labels=Labels.model_validate(_json(row["labels"])),
        )
        for row in rows
    ]


@router.post("/{topic_id}/situations/{situation_id}/rename", status_code=202)
async def rename_situation(
    topic_id: str,
    situation_id: str,
    db: DBConnection = Depends(get_db),
    arq_pool: ArqRedis = Depends(get_arq_pool),
    user: dict = Depends(require_role("analyst", "admin")),
) -> Response:
    """Ask the worker to name a Situation again over its current membership.

    Answers 202 once the job is queued. The current name moves into the
    Situation's former names when the new one is stored, and stays in place
    if the model call fails.
    """
    org_id = await _caller_org(db, topic_id, user)
    if not await situations_db.live_situation_exists(db, situation_id, topic_id, org_id=org_id):
        raise HTTPException(status_code=404, detail="Situation not found")

    await arq_pool.enqueue_job(
        "name_situation_job",
        situation_id,
        requested_by_analyst=True,
        _queue_name="arq:analyst",
        # The id anveshak.analyst.situation_naming.name_job_id gives the job,
        # so repeated requests queue one model call, not one each.
        _job_id=f"name_situation:{situation_id}",
    )
    log.info(
        "situations.rename.requested",
        topic_id=topic_id,
        situation_id=situation_id,
        user_id=user.get("sub"),
    )
    return Response(status_code=202)
