"""Unit tests for services/api db/sources repository."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest


@pytest.fixture
def mock_conn():
    return AsyncMock()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_list_sources_returns_tuple(mock_conn):
    from anveshak.api.db.sources import list_sources  # type: ignore[import]

    mock_conn.fetch.return_value = [
        {
            "id": "s1",
            "name": "NDTV",
            "platform": "web",
            "credibility_score": 75.0,
            "is_active": True,
            "last_checked_at": None,
            "total": 1,
        }
    ]
    items, total = await list_sources(mock_conn)
    assert len(items) == 1
    assert items[0]["name"] == "NDTV"
    assert "total" not in items[0]
    assert total == 1


@pytest.mark.unit
@pytest.mark.asyncio
async def test_get_source_score_returns_none_when_missing(mock_conn):
    from anveshak.api.db.sources import get_source_score  # type: ignore[import]

    mock_conn.fetchrow.return_value = None
    result = await get_source_score(mock_conn, "missing")
    assert result is None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_get_source_score_returns_float(mock_conn):
    from anveshak.api.db.sources import get_source_score  # type: ignore[import]

    mock_conn.fetchrow.return_value = {"credibility_score": 72.5}
    result = await get_source_score(mock_conn, "s1")
    assert result == 72.5


@pytest.mark.unit
@pytest.mark.asyncio
async def test_source_exists_true(mock_conn):
    from anveshak.api.db.sources import source_exists  # type: ignore[import]

    mock_conn.fetchrow.return_value = {"id": "s1"}
    assert await source_exists(mock_conn, "s1") is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_source_exists_false(mock_conn):
    from anveshak.api.db.sources import source_exists  # type: ignore[import]

    mock_conn.fetchrow.return_value = None
    assert await source_exists(mock_conn, "missing") is False


@pytest.mark.unit
@pytest.mark.asyncio
async def test_update_credibility_calls_both_sqls(mock_conn):
    """update_credibility must write score update AND audit log (AGENTS.md rule 8)."""
    from anveshak.api.db.sources import update_credibility  # type: ignore[import]

    now = datetime.now(UTC)
    await update_credibility(
        mock_conn,
        "s1",
        "audit-id",
        75.0,
        50.0,
        "deepfake amplification",
        "user:analyst1",
        now,
        '{"classification":"OPEN","domain":"osint","owner_org":"anveshak"}',
    )
    assert mock_conn.execute.await_count == 2
    calls = [c[0][0] for c in mock_conn.execute.call_args_list]
    assert any("UPDATE sources" in sql for sql in calls)
    assert any("INSERT INTO credibility_audit_log" in sql for sql in calls)


@pytest.mark.unit
def test_source_lists_carry_report_warning_count():
    """Settings > Sources reads warning counts off the list, not per source (#76)."""
    from anveshak.api.db.sources import (  # type: ignore[import]
        SQL_LIST_SOURCES,
        SQL_LIST_SOURCES_BELOW,
        SQL_LIST_SOURCES_BELOW_BY_ORG,
        SQL_LIST_SOURCES_BY_ORG,
    )

    for sql in (
        SQL_LIST_SOURCES,
        SQL_LIST_SOURCES_BY_ORG,
        SQL_LIST_SOURCES_BELOW,
        SQL_LIST_SOURCES_BELOW_BY_ORG,
    ):
        assert "AS report_warning_count" in sql


@pytest.mark.unit
def test_org_source_list_counts_only_the_orgs_report_warnings():
    """A source is global; its warnings on another org's reports must not count."""
    from anveshak.api.db import sources  # type: ignore[import]

    assert "t.org_id = $1" in sources._ORG_REPORT_WARNINGS_JOIN
    for sql in (sources.SQL_LIST_SOURCES_BY_ORG, sources.SQL_LIST_SOURCES_BELOW_BY_ORG):
        assert sources._ORG_REPORT_WARNINGS_JOIN in sql
        assert sources._ALL_REPORT_WARNINGS_JOIN not in sql


@pytest.mark.unit
@pytest.mark.asyncio
async def test_get_audit_log_returns_list(mock_conn):
    from anveshak.api.db.sources import get_audit_log  # type: ignore[import]

    mock_conn.fetch.return_value = [
        {
            "id": "a1",
            "source_id": "s1",
            "old_score": 75.0,
            "new_score": 50.0,
            "reason": "test",
            "changed_by": "user:x",
            "created_at": datetime.now(UTC),
        }
    ]
    result = await get_audit_log(mock_conn, "s1")
    assert len(result) == 1
    assert result[0]["old_score"] == 75.0
