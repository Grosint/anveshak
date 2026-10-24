"""Tests for Trackers feature — persistent analyst case files.

Trackers replace ephemeral Leiden narrative clusters with permanent,
analyst-owned objects that survive re-clustering cycles.

pytest.mark.unit — no external dependencies.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest


class _FakeRecord(dict):
    """Mimics asyncpg.Record: dict() conversion works."""

    pass


def asyncpg_record(data: dict) -> _FakeRecord:
    return _FakeRecord(data)


# ---------------------------------------------------------------------------
# 1. Migration / Schema: SQL constants exist and are well-formed
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestTrackerSQLConstants:
    """SQL constants for trackers must exist and match table schema."""

    def test_sql_insert_tracker_exists(self):
        from anveshak.api.db.trackers import SQL_INSERT_TRACKER

        sql = SQL_INSERT_TRACKER.lower()
        assert "insert into trackers" in sql

    def test_sql_insert_tracker_has_required_columns(self):
        from anveshak.api.db.trackers import SQL_INSERT_TRACKER

        sql = SQL_INSERT_TRACKER.lower()
        for col in [
            "id",
            "case_number",
            "org_id",
            "topic_id",
            "title",
            "status",
            "priority",
            "created_by",
            "created_at",
            "updated_at",
            "labels",
        ]:
            assert col in sql, f"SQL_INSERT_TRACKER must include {col}"

    def test_sql_insert_tracker_has_centroid(self):
        from anveshak.api.db.trackers import SQL_INSERT_TRACKER

        sql = SQL_INSERT_TRACKER.lower()
        assert "centroid" in sql, "SQL_INSERT_TRACKER must include centroid for cluster seeding"

    def test_sql_get_tracker_exists(self):
        from anveshak.api.db.trackers import SQL_GET_TRACKER

        sql = SQL_GET_TRACKER.lower()
        assert "trackers" in sql
        assert (
            "content_count" in sql or "tracker_content_items" in sql
        ), "SQL_GET_TRACKER should compute content/pending counts"

    def test_sql_get_tracker_includes_topic_name(self):
        """SQL_GET_TRACKER must JOIN topics to get topic_name."""
        from anveshak.api.db.trackers import SQL_GET_TRACKER

        sql = SQL_GET_TRACKER.lower()
        assert "topic_name" in sql, "SQL_GET_TRACKER must select topic_name"
        assert "topics" in sql, "SQL_GET_TRACKER must JOIN topics table"

    def test_sql_list_trackers_includes_topic_name(self):
        """SQL_LIST_TRACKERS_BY_ORG must include topic_name."""
        from anveshak.api.db.trackers import SQL_LIST_TRACKERS_BY_ORG

        sql = SQL_LIST_TRACKERS_BY_ORG.lower()
        assert "topic_name" in sql, "SQL_LIST_TRACKERS_BY_ORG must select topic_name"

    def test_sql_list_trackers_exists(self):
        from anveshak.api.db.trackers import SQL_LIST_TRACKERS_BY_ORG

        sql = SQL_LIST_TRACKERS_BY_ORG.lower()
        assert "trackers" in sql
        assert "org_id" in sql or "$1" in sql

    def test_sql_list_tracker_reports_exists(self):
        """SQL constant for listing reports by tracker must exist."""
        from anveshak.api.db.trackers import SQL_LIST_TRACKER_REPORTS

        sql = SQL_LIST_TRACKER_REPORTS.lower()
        assert "reports" in sql
        assert "tracker_id" in sql

    def test_sql_insert_tracker_content_exists(self):
        from anveshak.api.db.trackers import SQL_INSERT_TRACKER_CONTENT

        sql = SQL_INSERT_TRACKER_CONTENT.lower()
        assert "tracker_content_items" in sql
        assert "attached_by" in sql
        assert "on conflict" in sql, "Must use ON CONFLICT DO NOTHING for idempotency"

    def test_sql_confirm_content_exists(self):
        from anveshak.api.db.trackers import SQL_CONFIRM_CONTENT

        sql = SQL_CONFIRM_CONTENT.lower()
        assert "tracker_content_items" in sql
        assert "confirmed" in sql

    def test_sql_insert_exclusion_exists(self):
        from anveshak.api.db.trackers import SQL_INSERT_EXCLUSION

        sql = SQL_INSERT_EXCLUSION.lower()
        assert "tracker_content_exclusions" in sql

    def test_sql_insert_note_exists(self):
        from anveshak.api.db.trackers import SQL_INSERT_NOTE

        sql = SQL_INSERT_NOTE.lower()
        assert "tracker_notes" in sql
        assert "body" in sql

    def test_sql_insert_audit_log_exists(self):
        from anveshak.api.db.trackers import SQL_INSERT_AUDIT_LOG

        sql = SQL_INSERT_AUDIT_LOG.lower()
        assert "tracker_audit_log" in sql
        assert "action" in sql

    def test_sql_seed_from_cluster_exists(self):
        from anveshak.api.db.trackers import SQL_SEED_FROM_CLUSTER

        sql = SQL_SEED_FROM_CLUSTER.lower()
        assert "tracker_content_items" in sql
        assert "narrative_cluster" in sql or "content_items" in sql


# ---------------------------------------------------------------------------
# 2. Case number generation
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestCaseNumberGeneration:
    """Case numbers must follow TRK-YYYY-NNNN format."""

    @pytest.mark.asyncio
    async def test_generate_case_number_format(self):
        from anveshak.api.db.trackers import generate_case_number

        conn = AsyncMock()
        conn.fetchval = AsyncMock(return_value=42)

        case_number = await generate_case_number(conn)
        year = datetime.now(timezone.utc).year
        assert case_number == f"TRK-{year}-0042"

    @pytest.mark.asyncio
    async def test_generate_case_number_pads_to_four_digits(self):
        from anveshak.api.db.trackers import generate_case_number

        conn = AsyncMock()
        conn.fetchval = AsyncMock(return_value=1)

        case_number = await generate_case_number(conn)
        year = datetime.now(timezone.utc).year
        assert case_number == f"TRK-{year}-0001"


@pytest.mark.unit
class TestSeededCaseNumbersMatchTheGenerator:
    """A seed that writes case numbers must write the generator's format - issue #81.

    It must also move tracker_case_seq past them, or the next generated number
    restarts below the seeded ones and eventually collides with one.
    """

    SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"

    def _seeds_with_cases(self) -> list[Path]:
        return [
            p for p in sorted(self.SCRIPTS.glob("*.sql")) if "INSERT INTO trackers" in p.read_text()
        ]

    def test_some_seed_writes_cases(self):
        assert self._seeds_with_cases(), "the check below would pass vacuously"

    def test_every_case_number_in_a_seed_has_the_generated_format(self):
        for seed in self._seeds_with_cases():
            text = seed.read_text()
            numbers = re.findall(r"'([A-Z]{2,5}-\d{4}-\d+)'", text)
            assert numbers, f"{seed.name} inserts trackers but no case number was found"
            for number in numbers:
                assert re.fullmatch(r"TRK-\d{4}-\d{4,}", number), f"{seed.name}: {number}"

    def test_no_seed_reuses_a_sequence_number(self):
        for seed in self._seeds_with_cases():
            text = seed.read_text()
            # Only the trackers insert: the audit log repeats a case's own number.
            insert = text[text.index("INSERT INTO trackers") :]
            insert = insert[: insert.index("ON CONFLICT")]
            sequence = re.findall(r"'TRK-\d{4}-(\d+)'", insert)
            assert len(set(sequence)) == len(sequence), f"{seed.name} repeats {sequence}"

    def test_every_seed_advances_the_sequence_past_its_cases(self):
        for seed in self._seeds_with_cases():
            text = seed.read_text()
            assert "setval('tracker_case_seq'" in text, seed.name
            assert text.index("setval('tracker_case_seq'") > text.index("INSERT INTO trackers")


@pytest.mark.unit
class TestSeededAuditEntriesMatchTheApi:
    """A seeded audit entry reads like one the API wrote.

    The Case page words an entry from its action and detail keys. A seeded
    `content_attached`, an action the API never writes, rendered as raw JSON,
    and a priority change keyed `from`/`to` rendered as "Priority -> unknown".
    """

    SEED = Path(__file__).resolve().parents[2] / "scripts" / "seed_youth_grievance_capabilities.sql"
    REPOSITORY = (
        Path(__file__).resolve().parents[2]
        / "services"
        / "api"
        / "anveshak"
        / "api"
        / "db"
        / "trackers.py"
    )
    # The detail key the Case page reads for each action that has one.
    DETAIL_KEYS = {
        "priority_changed": "priority",
        "status_changed": "status",
        "assigned": "assigned_to",
    }

    def _seeded_entries(self) -> list[tuple[str, str]]:
        text = self.SEED.read_text()
        insert = text[text.index("INSERT INTO tracker_audit_log") :]
        insert = insert[: insert.index("ON CONFLICT")]
        return re.findall(
            r"\('cap-taud-\d+', '[^']+', '(\w+)',\s*'[^']+', '(\{.*?\})'::jsonb", insert
        )

    def test_some_entries_are_seeded(self):
        assert len(self._seeded_entries()) >= 8

    def test_every_seeded_action_is_one_the_api_writes(self):
        written = set(
            re.findall(r'_log_audit\(\s*conn,\s*[^,]+,\s*"(\w+)"', self.REPOSITORY.read_text())
        )
        assert {"created", "priority_changed", "status_changed"} <= written
        for action, _ in self._seeded_entries():
            assert action in written, action

    def test_every_seeded_detail_carries_the_key_the_case_page_reads(self):
        for action, detail in self._seeded_entries():
            if action in self.DETAIL_KEYS:
                assert self.DETAIL_KEYS[action] in json.loads(detail), (action, detail)


# ---------------------------------------------------------------------------
# 3. Repository functions
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestTrackerRepository:
    """Core repository functions for trackers."""

    @pytest.mark.asyncio
    async def test_create_tracker_returns_dict(self):
        from anveshak.api.db.trackers import create_tracker

        fake_row = asyncpg_record(
            {
                "id": "trk-1",
                "case_number": "TRK-2026-0001",
                "title": "Test Tracker",
                "status": "watching",
            }
        )
        conn = AsyncMock()
        conn.fetchval = AsyncMock(return_value=1)  # sequence
        conn.fetchrow = AsyncMock(return_value=fake_row)
        conn.execute = AsyncMock()

        result = await create_tracker(
            conn,
            topic_id="topic-1",
            title="Test Tracker",
            created_by="user-1",
            org_id="org-1",
        )
        assert result is not None
        assert result["case_number"] == "TRK-2026-0001"

    @pytest.mark.asyncio
    async def test_get_tracker_returns_none_when_missing(self):
        from anveshak.api.db.trackers import get_tracker

        conn = AsyncMock()
        conn.fetchrow = AsyncMock(return_value=None)

        result = await get_tracker(conn, "nonexistent")
        assert result is None

    @pytest.mark.asyncio
    async def test_get_tracker_returns_dict(self):
        from anveshak.api.db.trackers import get_tracker

        fake_row = asyncpg_record(
            {
                "id": "trk-1",
                "case_number": "TRK-2026-0001",
                "title": "Test",
                "status": "active",
                "content_count": 10,
                "pending_count": 3,
            }
        )
        conn = AsyncMock()
        conn.fetchrow = AsyncMock(return_value=fake_row)

        result = await get_tracker(conn, "trk-1")
        assert result is not None
        assert result["content_count"] == 10
        assert result["pending_count"] == 3

    @pytest.mark.asyncio
    async def test_add_note_returns_note(self):
        from anveshak.api.db.trackers import add_note

        conn = AsyncMock()
        conn.execute = AsyncMock()
        conn.fetchrow = AsyncMock(
            return_value=asyncpg_record(
                {
                    "id": "note-1",
                    "tracker_id": "trk-1",
                    "user_id": "user-1",
                    "user_name": "demo@anveshak.local",
                    "body": "This is a note",
                    "created_at": datetime.now(timezone.utc),
                }
            )
        )

        result = await add_note(conn, "trk-1", "user-1", "This is a note")
        assert result["body"] == "This is a note"
        assert result["user_id"] == "user-1"
        assert result["user_name"] == "demo@anveshak.local"
        # The note is read back by the id it was inserted under.
        inserted_id = conn.execute.call_args_list[0].args[1]
        assert conn.fetchrow.call_args.args[1] == inserted_id

    @pytest.mark.asyncio
    async def test_reject_content_inserts_exclusion(self):
        """Rejecting content must insert into exclusions AND delete from tracker_content_items."""
        from anveshak.api.db.trackers import reject_content

        conn = AsyncMock()
        conn.execute = AsyncMock()

        await reject_content(conn, "trk-1", "ci-1", "user-1")

        # delete + insert exclusion + audit log
        assert conn.execute.call_count >= 3
        calls_sql = [str(c) for c in conn.execute.call_args_list]

        has_delete = any("DELETE" in s and "tracker_content_items" in s for s in calls_sql)
        assert has_delete, "Must delete from tracker_content_items"

        has_exclusion = any("tracker_content_exclusions" in s for s in calls_sql)
        assert has_exclusion, "Must insert into tracker_content_exclusions"

        has_audit = any("tracker_audit_log" in s for s in calls_sql)
        assert has_audit, "Must write a tracker_audit_log row"


# ---------------------------------------------------------------------------
# 4. Status transitions
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestStatusTransitions:
    """Status change rules for trackers."""

    @pytest.mark.asyncio
    async def test_conclude_requires_closing_summary(self):
        """Concluding a tracker must require a closing_summary."""
        from anveshak.api.db.trackers import update_tracker_status

        conn = AsyncMock()
        conn.execute = AsyncMock()

        with pytest.raises((ValueError, Exception)):
            await update_tracker_status(
                conn,
                "trk-1",
                "concluded",
                "user-1",
                closing_summary=None,
            )

    @pytest.mark.asyncio
    async def test_conclude_with_summary_succeeds(self):
        from anveshak.api.db.trackers import update_tracker_status

        conn = AsyncMock()
        conn.execute = AsyncMock()

        # Should not raise
        await update_tracker_status(
            conn,
            "trk-1",
            "concluded",
            "user-1",
            closing_summary="Case closed. Chargesheet filed.",
        )
        assert conn.execute.called


# ---------------------------------------------------------------------------
# 5. Access control
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestTrackerAccess:
    """Org isolation for trackers."""

    @pytest.mark.asyncio
    async def test_verify_tracker_access_raises_on_wrong_org(self):
        from anveshak.api.db.trackers import verify_tracker_access

        conn = AsyncMock()
        conn.fetchrow = AsyncMock(return_value=asyncpg_record({"org_id": "org-A"}))

        user = {"sub": "user-1", "role": "analyst", "org_id": "org-B"}

        with pytest.raises(Exception):
            await verify_tracker_access(conn, "trk-1", user)

    @pytest.mark.asyncio
    async def test_verify_tracker_access_passes_for_same_org(self):
        from anveshak.api.db.trackers import verify_tracker_access

        conn = AsyncMock()
        conn.fetchrow = AsyncMock(return_value=asyncpg_record({"org_id": "org-A"}))

        user = {"sub": "user-1", "role": "analyst", "org_id": "org-A"}

        # Should not raise
        await verify_tracker_access(conn, "trk-1", user)


# ---------------------------------------------------------------------------
# 6. Notes immutability (no update/delete SQL exists)
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestNotesImmutability:
    """Tracker notes must be append-only — no update or delete operations."""

    def test_no_update_note_sql(self):
        from anveshak.api.db import trackers

        # There must be no SQL constant for updating notes
        attrs = [a for a in dir(trackers) if a.startswith("SQL_")]
        update_note = [a for a in attrs if "UPDATE" in a and "NOTE" in a]
        assert (
            len(update_note) == 0
        ), f"Notes are immutable — no UPDATE SQL allowed, found: {update_note}"

    def test_no_delete_note_sql(self):
        from anveshak.api.db import trackers

        attrs = [a for a in dir(trackers) if a.startswith("SQL_")]
        delete_note = [a for a in attrs if "DELETE" in a and "NOTE" in a]
        assert (
            len(delete_note) == 0
        ), f"Notes are immutable — no DELETE SQL allowed, found: {delete_note}"


# ---------------------------------------------------------------------------
# 7. SDK Pydantic model
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestTrackerModel:
    """Tracker Pydantic model must follow AGENTS.md rules."""

    def test_tracker_model_has_labels(self):
        """Every Pydantic model MUST have labels: Labels (non-Optional)."""
        import typing

        from anveshak.models.tracker import Tracker

        hints = typing.get_type_hints(Tracker)
        assert "labels" in hints, "Tracker model must have labels field"

    def test_tracker_model_has_required_fields(self):
        import typing

        from anveshak.models.tracker import Tracker

        hints = typing.get_type_hints(Tracker)
        for field in ["case_number", "topic_id", "title", "status", "priority", "created_by"]:
            assert field in hints, f"Tracker model must have {field}"


# ---------------------------------------------------------------------------
# 8. Scheduler: tracker matching SQL
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestTrackerMatching:
    """Auto-matching cycle must exist in scheduler."""

    def test_tracker_matching_function_exists(self):
        from anveshak.analyst.scheduler import _run_tracker_matching_cycle

        assert callable(_run_tracker_matching_cycle)

    def test_tracker_matching_loop_exists(self):
        from anveshak.analyst.scheduler import tracker_matching_loop

        assert callable(tracker_matching_loop)

    def test_tracker_matching_registered_in_lifespan(self):
        """tracker_matching_loop must be registered in the scheduler lifespan."""
        import inspect

        from anveshak.analyst import scheduler

        source = inspect.getsource(scheduler.lifespan)
        assert (
            "tracker_matching_loop" in source
        ), "tracker_matching_loop must be registered in lifespan task list"

    @pytest.mark.asyncio
    async def test_tracker_matching_skips_when_no_trackers(self):
        """When no active trackers exist, matching should complete without error."""
        from anveshak.analyst.scheduler import _run_tracker_matching_cycle

        conn = AsyncMock()
        conn.fetch = AsyncMock(return_value=[])  # no active trackers

        acq = AsyncMock()
        acq.__aenter__ = AsyncMock(return_value=conn)
        acq.__aexit__ = AsyncMock(return_value=False)

        pool = AsyncMock()
        pool.acquire = MagicMock(return_value=acq)

        # Should complete without error
        await _run_tracker_matching_cycle(pool)
        assert conn.fetch.called
