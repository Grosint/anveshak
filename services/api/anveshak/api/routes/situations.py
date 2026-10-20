"""Situation endpoints - issues #60, #62, #63, #64. See ADR 0008.

A Situation is one developing story inside a Topic, assembled from every
Narrative Cluster bound to it. The list lives in the Topic workspace's
intelligence view beside the narrative cards it will eventually replace.

A Situation's name is chosen by the analyst worker, never here: an analyst
asking for a new name queues the naming job (rule 5) and the list shows the
result once the worker has stored it.

The detail is the Situation's arc as one dated story, computed from signals
and content items on every request, never stored. Every date on it is a
Publication Time. Membership and the dated timeline are what the page is, so
a failure reading them fails the request; the identifiers that bound the
clusters are enrichment and fail open.

The list and the detail both carry each Situation's phase, Warning Time and
Observed For, derived from the same dated timeline at the wall clock's
Reference Time (#64), and the count of its signals nobody has acknowledged.

Promoting a Situation to a Case (#65) is the single analyst write that turns
a detected story into a committed investigation. The Case is titled with the
Situation's name and linked to every signal of it; the Situation itself is
left as it was.
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import date, datetime
from typing import Any, Literal, Optional

import structlog
from anveshak.clock import resolve_reference_time
from anveshak.db import DBConnection
from anveshak.jobs import ANALYST_CONTROL_QUEUE
from anveshak.models import (
    Labels,
    SituationDetail,
    SituationEvidence,
    SituationEvidenceItem,
    SituationFormerName,
    SituationIdentifier,
    SituationNarrative,
    SituationSummary,
    SituationTimelineEntry,
)
from arq.connections import ArqRedis
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from ..auth.rbac import get_user_org, is_super_admin, require_role
from ..db import audit as audit_db
from ..db import situations as situations_db
from ..db import topics as topics_db
from ..db import trackers as trackers_db
from ..db.pool import get_db
from ..settings import settings
from ..situation_phase import dated_signals, situation_phase, situation_warning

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
    if not rows:
        return []

    reference_time = resolve_reference_time()
    timelines: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for entry in await situations_db.list_timeline(db, None, topic_id, org_id=org_id):
        timelines[entry["situation_id"]].append(entry)
    activity: dict[str, list[date]] = defaultdict(list)
    for day in await situations_db.list_activity_days(
        db, None, topic_id, org_id=org_id, reference_time=reference_time
    ):
        activity[day["situation_id"]].append(day["day"])

    return [
        SituationSummary(
            **_summary_fields(row, timelines[row["id"]], activity[row["id"]], reference_time)
        )
        for row in rows
    ]


def _summary_fields(
    row: dict[str, Any],
    timeline: list[dict[str, Any]],
    activity_days: list[date],
    reference_time: datetime,
) -> dict[str, Any]:
    """The fields a list row and the detail header share.

    The phase and Warning Time are derived from the Situation's timeline rows
    and the days its member content was published, so the list and the
    detail can never disagree about them.
    """
    signals = dated_signals(timeline)
    return {
        "id": row["id"],
        "topic_id": row["topic_id"],
        "name": row["name"],
        "named_at": row["named_at"],
        "former_names": _former_names(row["name_history"]),
        "cluster_count": row["cluster_count"],
        "independent_source_count": row["independent_source_count"],
        "phase": situation_phase(
            signals,
            activity_days,
            reference_time=reference_time,
            quiet_window_days=settings.situation_quiet_window_days,
            resurgent_window_days=settings.situation_resurgent_window_days,
        ),
        "unacknowledged_signal_count": row["unacknowledged_signal_count"],
        "warning": situation_warning(signals),
        "created_at": row["created_at"],
        "narratives": [SituationNarrative(**n) for n in _json(row["narratives"]) or []],
        "labels": Labels.model_validate(_json(row["labels"])),
    }


async def _binding_identifiers(
    db: DBConnection, situation_id: str, topic_id: str, org_id: str
) -> list[SituationIdentifier] | None:
    """The shared identifiers, those binding alone first, or None when unreadable.

    Enrichment, so it fails open: the arc is valid without it, and the page
    says the detail is unavailable rather than showing an empty set.
    """
    weights = settings.situation_binding_weights
    try:
        rows = await situations_db.list_binding_identifiers(
            db,
            situation_id,
            topic_id,
            org_id=org_id,
            entity_types=[t for t, w in weights.items() if w > 0],
        )
    except Exception:
        log.warning(
            "situations.detail.enrichment_failed",
            step="binding_identifiers",
            topic_id=topic_id,
            situation_id=situation_id,
            exc_info=True,
        )
        return None
    identifiers = [
        SituationIdentifier(
            entity_type=row["entity_type"],
            entity_text=row["entity_text"],
            cluster_count=row["cluster_count"],
            binds_alone=weights[row["entity_type"]] >= settings.situation_binding_threshold,
        )
        for row in rows
    ]
    identifiers.sort(
        key=lambda i: (not i.binds_alone, -i.cluster_count, i.entity_type, i.entity_text)
    )
    return identifiers


@router.get("/{topic_id}/situations/{situation_id}", response_model=SituationDetail)
async def get_situation(
    topic_id: str,
    situation_id: str,
    db: DBConnection = Depends(get_db),
    user: dict = Depends(require_role("analyst", "admin", "viewer")),
) -> SituationDetail:
    """A Situation's arc: its timeline on Publication Time and what bound it.

    Each signal sits at the latest Publication Time among its evidence items,
    never at the time detection fired it. A signal with no dated evidence is
    left off the timeline and counted in undated_signal_count, and member
    items with no Publication Time are counted in undated_item_count.
    """
    org_id = await _caller_org(db, topic_id, user)
    row = await situations_db.get_situation(db, situation_id, topic_id, org_id=org_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Situation not found")

    reference_time = resolve_reference_time()
    entries = await situations_db.list_timeline(db, situation_id, topic_id, org_id=org_id)
    activity = await situations_db.list_activity_days(
        db, situation_id, topic_id, org_id=org_id, reference_time=reference_time
    )
    dated = [e for e in entries if e["published_at"] is not None]
    undated_items = await situations_db.count_undated_items(
        db, situation_id, topic_id, org_id=org_id
    )
    if len(dated) < len(entries):
        log.info(
            "situations.detail.undated_signals",
            topic_id=topic_id,
            situation_id=situation_id,
            count=len(entries) - len(dated),
        )

    return SituationDetail(
        **_summary_fields(row, entries, [a["day"] for a in activity], reference_time),
        timeline=[SituationTimelineEntry(**e) for e in dated],
        undated_item_count=undated_items,
        undated_signal_count=len(entries) - len(dated),
        binding_identifiers=await _binding_identifiers(db, situation_id, topic_id, org_id),
    )


@router.get(
    "/{topic_id}/situations/{situation_id}/timeline/{signal_id}/evidence",
    response_model=SituationEvidence,
)
async def get_timeline_evidence(
    topic_id: str,
    situation_id: str,
    signal_id: str,
    db: DBConnection = Depends(get_db),
    user: dict = Depends(require_role("analyst", "admin", "viewer")),
) -> SituationEvidence:
    """The content items behind one timeline entry, with their sources.

    The window runs over the dated items. An item with no Publication Time is
    listed last so the evidence stays traceable, but it never dates the entry.
    """
    org_id = await _caller_org(db, topic_id, user)
    labels = await situations_db.live_situation_labels(db, situation_id, topic_id, org_id=org_id)
    if labels is None:
        raise HTTPException(status_code=404, detail="Situation not found")

    rows = await situations_db.list_signal_evidence(
        db, situation_id, topic_id, signal_id, org_id=org_id
    )
    if not rows:
        raise HTTPException(status_code=404, detail="Timeline entry not found")

    items = [
        SituationEvidenceItem(
            id=r["id"],
            title=r["title"],
            url=r["url"],
            published_at=r["published_at"],
            source_id=r["source_id"],
            source_name=r["source_name"],
            platform=r["platform"],
            source_credibility=r["source_credibility"],
        )
        for r in rows
        if r["id"] is not None
    ]
    dates = [i.published_at for i in items if i.published_at is not None]
    return SituationEvidence(
        situation_id=situation_id,
        signal_id=signal_id,
        signal_type=rows[0]["signal_type"],
        published_at=max(dates, default=None),
        earliest_published_at=min(dates, default=None),
        items=items,
        labels=Labels.model_validate(_json(labels)),
    )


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
        _queue_name=ANALYST_CONTROL_QUEUE,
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


class PromoteSituationRequest(BaseModel):
    model_config = ConfigDict(strict=True)
    external_case_ref: Optional[str] = Field(default=None, max_length=200)
    priority: Literal["low", "medium", "high", "critical"] = "medium"
    status: Literal["watching", "active"] = "active"


UNNAMED_SITUATION_DETAIL = (
    "This Situation has not been named yet, so it cannot become a Case. "
    "Promote it once naming completes, or ask for a new name if naming failed."
)


@router.post("/{topic_id}/situations/{situation_id}/promote", status_code=status.HTTP_201_CREATED)
async def promote_situation(
    topic_id: str,
    situation_id: str,
    req: PromoteSituationRequest,
    request: Request,
    db: DBConnection = Depends(get_db),
    user: dict = Depends(require_role("analyst", "admin")),
) -> dict[str, Any]:
    """Promote a Situation to a Case and link every signal of it to the Case.

    The Case is titled with the Situation's name. An unnamed Situation is
    refused with 409 rather than titled with a cluster label, because the
    title would then be one the analyst never saw the Situation called.
    """
    org_id = await _caller_org(db, topic_id, user)
    async with db.transaction():
        situation = await situations_db.get_live_situation(
            db, situation_id, topic_id, org_id=org_id
        )
        if situation is None:
            raise HTTPException(status_code=404, detail="Situation not found")
        if not situation["name"]:
            log.info(
                "situations.promote.refused",
                topic_id=topic_id,
                situation_id=situation_id,
                reason="unnamed",
            )
            raise HTTPException(status_code=409, detail=UNNAMED_SITUATION_DETAIL)

        tracker = await trackers_db.create_tracker_from_situation(
            db,
            situation,
            user["sub"],
            org_id=org_id,
            external_case_ref=req.external_case_ref,
            status=req.status,
            priority=req.priority,
        )
        await audit_db.log_action(
            db,
            user["sub"],
            "tracker.create_from_situation",
            "tracker",
            tracker["id"],
            {
                "situation_id": situation_id,
                "topic_id": topic_id,
                "signal_count": tracker["signal_count"],
            },
            request.client.host if request.client else "",
        )
    if tracker["signal_count"] == 0:
        # A Situation's clusters can carry no signal yet; the Case is still
        # valid, but its signals tab will be empty and the analyst should know why.
        log.info(
            "situations.promote.no_signals",
            topic_id=topic_id,
            situation_id=situation_id,
            tracker_id=tracker["id"],
        )
    log.info(
        "situations.promoted",
        topic_id=topic_id,
        situation_id=situation_id,
        tracker_id=tracker["id"],
        signal_count=tracker["signal_count"],
        user_id=user.get("sub"),
    )
    return tracker
