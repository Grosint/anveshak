"""The API's health writes: create_source's first contact and check-health."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from anveshak.source_health import HealthOutcome, HealthTransition
from fastapi import HTTPException

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

_USER = {"sub": "u-1", "user_id": "u-1", "role": "analyst", "org_id": "org-test"}


def _transition(current: str, failures: int = 0, previous: str = "unverified"):
    return HealthTransition(previous=previous, current=current, consecutive_failures=failures)


async def _check(platform: str, *, probe=None, record=None):
    from anveshak.api.routes import sources

    record = record or AsyncMock(return_value=_transition("healthy"))
    patches = [
        patch.object(sources.sources_db, "verify_source_access", new=AsyncMock()),
        patch.object(
            sources.sources_db,
            "get_source_for_health",
            new=AsyncMock(return_value={"id": "src-1", "platform": platform, "url_or_handle": "x"}),
        ),
        patch.object(sources, "record_outcome", new=record),
    ]
    if probe is not None:
        patches.append(patch.dict(sources._PROBES, {platform: probe}))
    with patches[0], patches[1], patches[2], patches[3] if probe else patch.dict({}):
        return await sources.check_source_health(source_id="src-1", db=AsyncMock(), user=_USER)


@pytest.mark.parametrize("platform", ["darkweb", "telegram", "twitter", "reddit"])
async def test_an_unprobeable_platform_is_refused_and_nothing_is_written(platform):
    record = AsyncMock()

    with pytest.raises(HTTPException) as refused:
        await _check(platform, record=record)

    assert refused.value.status_code == 422
    assert refused.value.detail
    record.assert_not_awaited()


async def test_a_manual_probe_never_takes_a_source_down():
    record = AsyncMock(return_value=_transition("degraded", 2, previous="degraded"))

    result = await _check(
        "rss", probe=AsyncMock(return_value=HealthOutcome.hard("HTTP 503")), record=record
    )

    assert record.await_args.kwargs == {"may_go_down": False}
    assert result["health_status"] == "degraded"
    assert result["health_error"] == "HTTP 503"


async def _create(platform: str, *, probe=None, record=None):
    from anveshak.api.routes import sources

    request = MagicMock()
    request.client = None
    conn = MagicMock()
    conn.transaction.return_value.__aenter__ = AsyncMock()
    conn.transaction.return_value.__aexit__ = AsyncMock(return_value=False)
    record = record or AsyncMock(return_value=_transition("healthy"))
    with (
        patch.object(sources, "sources_db") as sources_db,
        patch.object(sources, "audit_db") as audit_db,
        patch.object(sources, "record_outcome", new=record),
        patch.object(sources, "_probe_rss", new=probe or AsyncMock()),
        patch.object(sources, "_probe_web", new=probe or AsyncMock()),
    ):
        for name in (
            "insert_source",
            "log_creation_baseline",
            "add_org_source",
            "add_topic_source",
        ):
            setattr(sources_db, name, AsyncMock())
        audit_db.log_action = AsyncMock()
        req = sources.CreateSourceRequest(
            name="n", url_or_handle="https://x.example", platform=platform
        )
        return await sources.create_source(req=req, request=request, db=conn, user=_USER), record


async def test_a_new_feed_reports_the_health_its_first_contact_wrote():
    result, record = await _create("rss", probe=AsyncMock(return_value=HealthOutcome.healthy()))

    assert result["health_status"] == "healthy"
    record.assert_awaited_once()


async def test_a_new_social_source_stays_unverified_with_no_write():
    result, record = await _create("telegram")

    assert result["health_status"] == "unverified"
    record.assert_not_awaited()
