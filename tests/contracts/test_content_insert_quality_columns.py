"""Every INSERT INTO content_items writes a quality verdict (ADR 0011).

The database refuses a row without one, since content_quality has no default
and the gate and ruleset are NOT NULL. This test fails the build before that,
on the writer added later that forgot to classify, including SQL files that
only run on a fresh database.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve()
while not (ROOT / "pyproject.toml").exists() or not (ROOT / "sdk").is_dir():
    ROOT = ROOT.parent

SCANNED = ("services", "sdk", "scripts", "benchmark")
REQUIRED = ("content_quality", "quality_gate", "quality_ruleset")
INSERT = re.compile(r"INSERT\s+INTO\s+content_items\s*\(([^)]*)\)", re.IGNORECASE)


def _sources() -> list[Path]:
    files: list[Path] = []
    for top in SCANNED:
        for suffix in ("*.py", "*.sql"):
            files.extend(
                p
                for p in (ROOT / top).rglob(suffix)
                if ".venv" not in p.parts and "node_modules" not in p.parts
            )
    return sorted(files)


def _inserts() -> list[tuple[str, int, list[str]]]:
    found = []
    for path in _sources():
        text = path.read_text(encoding="utf-8")
        for match in INSERT.finditer(text):
            columns = [c.strip().lower() for c in match.group(1).split(",")]
            line = text.count("\n", 0, match.start()) + 1
            found.append((f"{path.relative_to(ROOT)}:{line}", columns))
    return found


def test_the_scan_finds_the_known_writers():
    """Guard the scanner itself, so a regex that matches nothing cannot pass."""
    locations = {location.split(":")[0] for location, _columns in _inserts()}
    for writer in (
        "services/scraper/anveshak/scraper/jobs.py",
        "services/social/anveshak/social/ingest.py",
        "services/api/anveshak/api/db/tipline.py",
        "services/api/anveshak/api/db/vision.py",
        "services/vision/anveshak/vision/db/__init__.py",
    ):
        assert writer in locations, f"{writer} has no INSERT INTO content_items any more"


@pytest.mark.parametrize(("location", "columns"), _inserts(), ids=lambda v: str(v)[:60])
def test_insert_writes_the_verdict(location: str, columns: list[str]):
    missing = [c for c in REQUIRED if c not in columns]
    assert not missing, (
        f"{location} inserts into content_items without {missing}. "
        "Classify with anveshak.quality.classify and write all three (ADR 0011)."
    )
