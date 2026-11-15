"""scripts/pipeline_health.py content quality verdicts, on rows shaped like psql output.

psql -A prints every value as text and NULL as an empty string, so the rows
here are strings, as the live check sees them.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit


def _repo_root() -> Path:
    path = Path(__file__).resolve()
    while not (path / "uv.lock").is_file():
        path = path.parent
    return path


def _load():
    spec = importlib.util.spec_from_file_location(
        "pipeline_health", _repo_root() / "scripts" / "pipeline_health.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("pipeline_health", module)
    spec.loader.exec_module(module)
    return module


ph = _load()


def _source(**overrides: str) -> dict:
    row = {
        "id": "s1",
        "name": "Outlet",
        "platform": "rss",
        "items": "20",
        "avg_clean_chars": "2400",
        "repeated_title_items": "0",
    }
    row.update(overrides)
    return row


def _repeat(head: str = "10000", repeated: str = "0") -> dict:
    return {"source_id": "s1", "head_chars": head, "repeated_chars": repeated}


def test_healthy_source_has_no_warning() -> None:
    stats = ph.evaluate_content_quality([_source()], [_repeat()], [])
    assert stats["warnings"] == []
    assert stats["sources"][0]["status"] == "OK"


def test_short_bodies_warn() -> None:
    # The Hindu stored its 173-char RSS summary in place of the article.
    stats = ph.evaluate_content_quality([_source(avg_clean_chars="173")], [_repeat()], [])
    assert any("173 chars" in w for w in stats["warnings"])


def test_repeated_titles_warn() -> None:
    # India Express titles were all "_Sections_".
    stats = ph.evaluate_content_quality([_source(repeated_title_items="20")], [_repeat()], [])
    assert any("share a title" in w for w in stats["warnings"])


def test_title_share_at_the_limit_does_not_warn() -> None:
    stats = ph.evaluate_content_quality([_source(repeated_title_items="2")], [_repeat()], [])
    assert stats["warnings"] == []


def test_repeated_lines_warn() -> None:
    stats = ph.evaluate_content_quality([_source()], [_repeat(repeated="4200")], [])
    assert any("site clutter" in w for w in stats["warnings"])


def test_repeated_lines_need_enough_items() -> None:
    stats = ph.evaluate_content_quality([_source(items="3")], [_repeat(repeated="9000")], [])
    assert stats["sources"][0]["repeated_line_share"] is None
    assert not any("site clutter" in w for w in stats["warnings"])


def test_null_values_from_psql_are_read_as_zero() -> None:
    stats = ph.evaluate_content_quality(
        [_source(avg_clean_chars="", repeated_title_items="")], [_repeat(head="")], []
    )
    assert stats["sources"][0]["repeated_line_share"] is None
    assert any("no clean_text stored" in w for w in stats["warnings"])
    assert not any("under 500" in w for w in stats["warnings"])


def test_topic_with_only_single_source_clusters_warns() -> None:
    topics = [{"name": "T", "clusters": "40", "multi_source_clusters": "0", "signals": ""}]
    stats = ph.evaluate_content_quality([], [], topics)
    assert any("forming per outlet" in w for w in stats["warnings"])
    assert stats["topics"][0]["signals"] == 0


def test_topic_with_a_multi_source_cluster_is_ok() -> None:
    topics = [{"name": "T", "clusters": "40", "multi_source_clusters": "1", "signals": "1"}]
    stats = ph.evaluate_content_quality([], [], topics)
    assert stats["warnings"] == []


def test_topic_without_clusters_is_ok() -> None:
    topics = [{"name": "T", "clusters": "0", "multi_source_clusters": "0", "signals": "0"}]
    stats = ph.evaluate_content_quality([], [], topics)
    assert stats["warnings"] == []
    assert stats["topics"][0]["multi_source_share"] is None


def test_format_renders_every_source_and_topic() -> None:
    topics = [{"name": "Topic A", "clusters": "2", "multi_source_clusters": "1", "signals": "1"}]
    stats = ph.evaluate_content_quality([_source(name="Outlet A")], [_repeat()], topics)
    text = ph.format_content_quality(stats)
    assert "Outlet A" in text
    assert "Topic A" in text
    assert "50%" in text
