"""Invariant tests for the analyst's clustering thresholds.

pytest.mark.unit -- no external dependencies.

Full clustering builds its graph on the blended similarity at
clustering_similarity_threshold; incremental assignment puts a new item into an
existing cluster on cosine at cluster_assign_threshold. If the graph threshold
rose above the assign threshold, an item could join a cluster incrementally that
the next full run would never put there, so clusters would change shape between
runs with no new content.

See: learned/threshold-and-setting-invariants.md, issue #108.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from anveshak.analyst.settings import AnalystSettings

COMPOSE = Path(__file__).resolve().parents[2] / "infra" / "compose.yml"


@pytest.mark.unit
class TestClusteringThresholdInvariants:
    def test_graph_threshold_not_above_assign_threshold(self):
        s = AnalystSettings()
        assert s.clustering_similarity_threshold <= s.cluster_assign_threshold, (
            f"clustering_similarity_threshold ({s.clustering_similarity_threshold}) > "
            f"cluster_assign_threshold ({s.cluster_assign_threshold})"
        )

    def test_compose_default_matches_settings_default(self):
        """The compose default always reaches the container, so it is the live value."""
        expected = f"${{CLUSTERING_SIMILARITY_THRESHOLD:-{AnalystSettings().clustering_similarity_threshold:.2f}}}"
        lines = [
            line
            for line in COMPOSE.read_text(encoding="utf-8").splitlines()
            if "CLUSTERING_SIMILARITY_THRESHOLD:" in line
        ]
        assert lines, "CLUSTERING_SIMILARITY_THRESHOLD missing from infra/compose.yml"
        for line in lines:
            assert expected in line, f"compose default differs from settings: {line.strip()}"
