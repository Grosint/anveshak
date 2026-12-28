"""Tests for latent bugs: orphan_enqueued_at + JSONB codec consistency.

Bug 1: orphan_enqueued_at column missing from schema → orphan sweep crashes
Bug 2: JSONB double-encoding, values stored as JSON string scalars (ADR 0012)
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_SERVICES_DIR = Path(__file__).resolve().parents[2] / "services"


# ===========================================================================
# Bug 1: orphan_enqueued_at must exist in migration
# ===========================================================================


class TestOrphanEnqueuedAtColumn:
    """Column orphan_enqueued_at must exist in the DB schema."""

    def test_orphan_enqueued_at_in_migration(self):
        """A migration must ADD orphan_enqueued_at to content_items."""
        migrations_dir = _SERVICES_DIR / "api" / "migrations" / "versions"
        found = False
        for f in sorted(migrations_dir.glob("*.py")):
            content = f.read_text(errors="ignore")
            if "orphan_enqueued_at" in content:
                found = True
                break
        assert found, (
            "No migration creates 'orphan_enqueued_at' column on content_items. "
            "Orphan sweep (scheduler.py:64) references it but column doesn't exist."
        )


# ===========================================================================
# Bug 2: JSONB codec — shared pool utility + safe parsing
# ===========================================================================


class TestSharedPoolUtility:
    """SDK must provide a shared create_db_pool with JSONB codec."""

    def test_sdk_create_db_pool_exists(self):
        """anveshak.db module must export create_db_pool function."""
        try:
            from anveshak.db import create_db_pool
        except ImportError:
            pytest.fail(
                "anveshak.db.create_db_pool not found — "
                "SDK must provide shared pool with JSONB codec"
            )
        import asyncio

        assert asyncio.iscoroutinefunction(create_db_pool), "create_db_pool must be async"


_SCANNED_DIRS = [
    _SERVICES_DIR,
    _SERVICES_DIR.parent / "sdk",
    _SERVICES_DIR.parent / "scripts",
    _SERVICES_DIR.parent / "benchmark",
]

# A module that talks to Postgres: it executes SQL through an asyncpg connection.
_RUNS_SQL = re.compile(r"\.(execute|executemany|fetch|fetchrow|fetchval)\(")

# json.dumps in a module that runs SQL is presumed to feed a jsonb parameter.
# These calls do not, and each says where its output goes instead.
_JSON_DUMPS_NOT_A_DB_PARAM: dict[str, str] = {
    "services/analyst/anveshak/analyst/scheduler.py::f.write(json.dumps(": "JSONL archive file",
    "services/api/anveshak/api/routes/export.py::return json.dumps(": "HTTP export body",
    "scripts/test_multilingual_pipeline.py::sys.__stdout__.write(": "stdout report",
    "scripts/backfill_sponsored_identifiers.py::archive.write(json.dumps(": "JSONL archive file",
    "scripts/test_analyst_models.py::sys.__stdout__.write(": "stdout report",
    "scripts/reextract_content.py::print(json.dumps(": "stdout summary",
    "scripts/delete_bundled_live_items.py::out.write(json.dumps(": "JSONL archive file",
    'scripts/label_golden.py::json.dumps({"topic": meta': "labelling snapshot file",
    'scripts/label_golden.py::"".join(json.dumps(item': "golden-set JSONL file",
    "scripts/label_golden.py::json.dumps(meta, ensure_ascii=False, indent=2)": "golden-set topic file",
}


def _python_files():
    for top in _SCANNED_DIRS:
        for path in top.rglob("*.py"):
            if "__pycache__" in path.parts or "migrations" in path.parts:
                continue
            yield path


def _code_lines(path: Path):
    for number, line in enumerate(path.read_text(errors="ignore").splitlines(), 1):
        if not line.lstrip().startswith("#"):
            yield number, line


def _rel(path: Path) -> str:
    return path.relative_to(_SERVICES_DIR.parent).as_posix()


class TestJsonbValuesAreObjects:
    """ADR 0012: a jsonb parameter is the object, and a jsonb value read back is used as it is.

    The codec in create_db_pool serialises and decodes, and refuses a str at
    runtime. Unit tests mock the pool and never reach the codec, so these pins
    catch the same mistakes statically.
    """

    def test_no_text_cast_into_jsonb(self):
        """`$1::text::jsonb` exists only to smuggle JSON text past a codec."""
        violations = [
            f"{_rel(path)}:{n}: {line.strip()[:120]}"
            for path in _python_files()
            for n, line in _code_lines(path)
            if "::text::jsonb" in line
        ]
        assert not violations, "Bind the object as $N::jsonb instead:\n" + "\n".join(violations)

    def test_no_string_unwrap_of_a_jsonb_value(self):
        """`json.loads(x) if isinstance(x, str) else x` is the reader-side workaround."""
        violations = []
        for path in _python_files():
            lines = list(_code_lines(path))
            for i, (n, line) in enumerate(lines):
                if "json.loads(" not in line:
                    continue
                window = " ".join(text for _, text in lines[max(0, i - 2) : i + 1])
                if re.search(r"isinstance\([^)]*,\s*str\)", window):
                    violations.append(f"{_rel(path)}:{n}: {line.strip()[:120]}")
        assert not violations, (
            "A jsonb value arrives decoded; use it as it is (ADR 0012). If the value "
            "is genuinely text from elsewhere, parse it without an isinstance(str) "
            "branch:\n" + "\n".join(violations)
        )

    def test_no_json_dumps_beside_sql(self):
        """json.dumps in a module that runs SQL double-encodes a jsonb parameter."""
        violations = []
        for path in _python_files():
            text = path.read_text(errors="ignore")
            if not _RUNS_SQL.search(text):
                continue
            for n, line in _code_lines(path):
                if "json.dumps(" not in line and "model_dump_json(" not in line:
                    continue
                if any(snippet in line for snippet in _allowed_snippets(path)):
                    continue
                violations.append(f"{_rel(path)}:{n}: {line.strip()[:120]}")
        assert not violations, (
            "Bind the object to a jsonb parameter, not its JSON text (ADR 0012). If "
            "this call feeds a file, Redis, HTTP or a hash, add it to "
            "_JSON_DUMPS_NOT_A_DB_PARAM with where its output goes:\n" + "\n".join(violations)
        )


def _allowed_snippets(path: Path) -> list[str]:
    """Allowlist keys are "<path relative to the repo>::<snippet on the line>"."""
    rel = _rel(path)
    return [
        snippet
        for entry in _JSON_DUMPS_NOT_A_DB_PARAM
        for entry_path, _, snippet in [entry.partition("::")]
        if entry_path == rel
    ]
