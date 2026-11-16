"""Every INSERT INTO content_items writes a quality verdict (ADR 0011).

The database refuses a row without one, since content_quality has no default
and the gate and ruleset are NOT NULL. This test fails the build before that,
on the writer added later that forgot to classify, and it covers the seed SQL
that only runs on a fresh database.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from anveshak.quality import current_ruleset
from anveshak.quality_settings import QualitySettings

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve()
while not (ROOT / "pyproject.toml").exists() or not (ROOT / "sdk").is_dir():
    ROOT = ROOT.parent

SCANNED = ("services", "sdk", "scripts", "benchmark")
REQUIRED = ("content_quality", "quality_gate", "quality_ruleset")
INSERT = re.compile(r"INSERT\s+INTO\s+content_items\s*\(([^)]*)\)", re.IGNORECASE)
# The ruleset literal a seed claims its rows were decided under.
SEED_RULESET = re.compile(r"'(\d+:[0-9a-f]{8})'")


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
        "scripts/seed_demo.sql",
    ):
        assert writer in locations, f"{writer} has no INSERT INTO content_items any more"


@pytest.mark.parametrize(("location", "columns"), _inserts(), ids=lambda v: str(v)[:60])
def test_insert_writes_the_verdict(location: str, columns: list[str]):
    missing = [c for c in REQUIRED if c not in columns]
    assert not missing, (
        f"{location} inserts into content_items without {missing}. "
        "Classify with anveshak.quality.classify and write all three (ADR 0011)."
    )


def test_seeds_claim_the_current_ruleset():
    """A seed's literal ruleset must be the shipped one.

    Seeds write a literal verdict, decided by hand against the rules in force.
    When a rule or a default threshold changes, this fails, so the seeds are
    looked at again rather than claiming a ruleset that no longer exists.
    """
    shipped = current_ruleset(QualitySettings.model_construct())
    for path in sorted((ROOT / "scripts").glob("*.sql")):
        text = path.read_text(encoding="utf-8")
        if not INSERT.search(text):
            continue
        claimed = set(SEED_RULESET.findall(text))
        assert claimed == {shipped}, f"{path.name} claims {claimed}, shipped is {shipped}"
