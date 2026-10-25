"""Every calendar boundary in SQL is taken in UTC - issue #84.

DATE_TRUNC, TO_CHAR and a ::date cast over a timestamptz all work in the
Postgres session time zone, and nothing in the deployment pins that zone.
A query that leaves it implicit is correct only while the session happens to
be UTC, and goes silently a day off when it is not.

The live check is tests/integration/test_utc_day_boundaries.py. This source
scan catches a new query before it reaches the database, by refusing any SQL
line that takes one of these boundaries without naming UTC on the same line.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.contract


def _repo_root() -> Path:
    """The directory holding both AGENTS.md and services/, found by search."""
    for path in Path(__file__).resolve().parents:
        if (path / "AGENTS.md").is_file() and (path / "services").is_dir():
            return path
    raise RuntimeError("repository root not found above this test")


REPO_ROOT = _repo_root()
ROOTS = [REPO_ROOT / "services", REPO_ROOT / "sdk", REPO_ROOT / "scripts"]

# date_trunc(field, ts, 'UTC') and (ts AT TIME ZONE 'UTC') both name UTC on
# the line, so one rule covers either form.
_BOUNDARY = re.compile(r"\bdate_trunc\s*\(|\bto_char\s*\(|::date\b", re.IGNORECASE)
_UTC = re.compile(r"'UTC'", re.IGNORECASE)
# A 'UTC' in a trailing SQL comment must not excuse the code before it.
_SQL_COMMENT = re.compile(r"--.*$")


def _source_files() -> list[Path]:
    return sorted(
        path
        for root in ROOTS
        for path in root.rglob("*.py")
        if not {"tests", ".venv"} & set(path.relative_to(REPO_ROOT).parts)
    )


def test_the_scan_sees_the_known_queries():
    """Guards the scan itself: an empty file list would pass vacuously."""
    names = {path.name for path in _source_files()}
    assert {"timeline.py", "actors.py", "intelligence.py", "scheduler.py"} <= names


def test_every_calendar_boundary_names_utc():
    offenders = [
        f"{path.relative_to(REPO_ROOT)}:{number}: {line.strip()}"
        for path in _source_files()
        for number, line in enumerate(path.read_text().splitlines(), start=1)
        if _BOUNDARY.search(line) and not _UTC.search(_SQL_COMMENT.sub("", line))
    ]
    assert not offenders, (
        "Calendar boundaries taken in the session time zone. Truncate with "
        "DATE_TRUNC(field, ts, 'UTC') or cast (ts AT TIME ZONE 'UTC'):\n" + "\n".join(offenders)
    )
