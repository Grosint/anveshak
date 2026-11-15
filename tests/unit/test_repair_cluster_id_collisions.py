"""scripts/repair_cluster_id_collisions.py: which cluster rows an ID collision damaged."""

from __future__ import annotations

import importlib.util
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

pytestmark = pytest.mark.unit


def _load() -> ModuleType:
    path = Path(__file__).resolve()
    while not (path / "uv.lock").is_file():
        path = path.parent
    spec = importlib.util.spec_from_file_location(
        "repair_cluster_id_collisions", path / "scripts" / "repair_cluster_id_collisions.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolve their module through sys.modules.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


repair = _load()

NOW = datetime(2026, 11, 15, 16, 0, tzinfo=UTC)
ARCHIVE_AFTER = timedelta(days=90)


def _reason(**overrides: Any) -> str | None:
    fields: dict[str, Any] = dict(
        id="c1",
        topic_id="t1",
        item_count=4,
        independent_source_count=3,
        archived_at=None,
        linked_count=4,
        linked_sources=3,
        last_captured_at=NOW - timedelta(days=1),
    )
    fields.update(overrides)
    return repair.damage_reason(repair.ClusterState(**fields), ARCHIVE_AFTER)


def test_a_live_cluster_whose_members_match_its_count_is_healthy() -> None:
    assert _reason() is None


def test_a_cluster_with_more_members_linked_than_it_counts_was_overwritten() -> None:
    assert _reason(item_count=2, linked_count=9) == "overwritten"


def test_a_cluster_that_lost_members_to_retention_is_healthy() -> None:
    assert _reason(item_count=7, linked_count=3) is None


def test_an_archived_cluster_with_a_member_newer_than_the_staleness_cutoff_was_re_formed() -> None:
    assert _reason(archived_at=NOW) == "formed_into_archived_row"


def test_a_cluster_archived_for_staleness_keeps_its_members() -> None:
    assert _reason(archived_at=NOW, last_captured_at=NOW - timedelta(days=120)) is None
