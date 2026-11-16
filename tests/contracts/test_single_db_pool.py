"""Every process opens its database pool through anveshak.db.create_db_pool (ADR 0012).

create_db_pool registers the one JSONB codec, which serialises a jsonb parameter
and refuses a pre-serialised string. A raw asyncpg.create_pool or
asyncpg.connect has no codec, so the same writer is correct on one pool and
double-encodes on the other. That split is how test fixtures and scripts hid
the double-encoding bug from the suite for as long as they used raw pools.

The allowlist names each exception with the reason it needs a raw connection.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit


def _repo_root() -> Path:
    path = Path(__file__).resolve()
    while not (path / "AGENTS.md").exists() or not (path / "sdk").is_dir():
        if path.parent == path:
            raise RuntimeError("repository root not found")
        path = path.parent
    return path


_ROOT = _repo_root()
_SCANNED = ("services", "sdk", "scripts", "benchmark", "tests")
# `asyncpg.create_pool(...)`, and `from asyncpg import create_pool`, which
# would otherwise slip past the call pattern.
_RAW_POOL = re.compile(
    r"\basyncpg\s*\.\s*(create_pool|connect)\s*\("
    r"|\bfrom\s+asyncpg(\.pool)?\s+import\s+[^#\n]*\b(create_pool|connect)\b"
)

# Path relative to the repo root -> reason. Keep this short.
ALLOWED: dict[str, str] = {
    "sdk/anveshak/db.py": "create_db_pool itself",
}


def _scanned_files() -> list[Path]:
    files: list[Path] = []
    for top in _SCANNED:
        for path in (_ROOT / top).rglob("*.py"):
            parts = set(path.parts)
            if "__pycache__" in parts or ".venv" in parts or "node_modules" in parts:
                continue
            files.append(path)
    return files


def test_no_raw_asyncpg_pool_outside_the_sdk():
    violations = []
    for path in _scanned_files():
        rel = path.relative_to(_ROOT).as_posix()
        if rel in ALLOWED:
            continue
        for number, line in enumerate(path.read_text(errors="ignore").splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            if _RAW_POOL.search(line):
                violations.append(f"{rel}:{number}: {line.strip()[:120]}")
    assert not violations, (
        "Raw asyncpg pool or connection outside sdk/anveshak/db.py. Use "
        "anveshak.db.create_db_pool so the JSONB codec applies (ADR 0012), or add "
        "the file to ALLOWED with a reason:\n" + "\n".join(violations)
    )


def test_allowlist_has_no_stale_entries():
    """An entry for a file that no longer opens a raw pool is noise; drop it."""
    stale = [
        rel
        for rel in ALLOWED
        if not (_ROOT / rel).exists() or not _RAW_POOL.search((_ROOT / rel).read_text())
    ]
    assert not stale, f"ALLOWED entries with no raw pool any more: {stale}"
