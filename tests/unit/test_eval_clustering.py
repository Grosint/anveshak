"""The clustering eval harness measures what it claims to.

Metrics are checked against worked examples done by hand. The threshold sweep
runs the analyst's real find_narrative_clusters on hand-built vectors; the
real model comparison runs inside the analyst container; its results go in
hardware.md.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import numpy as np
import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "eval_clustering.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("eval_clustering", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["eval_clustering"] = module
    spec.loader.exec_module(module)
    return module


eval_clustering = _load_script()

# Four unit vectors in 2D. Pairwise cosines:
# 0-1 0.80, 0-2 0.60, 0-3 0.00, 1-2 0.96, 1-3 0.60, 2-3 0.80
VECTORS = np.array([[1.0, 0.0], [0.8, 0.6], [0.6, 0.8], [0.0, 1.0]])


class TestPairAuc:
    def test_worked_example_over_all_pairs(self):
        # One same-story pair (0-1, 0.80) against five others:
        # above 0.60, 0.00, 0.60; tied with 0.80; below 0.96.
        auc = eval_clustering.pair_auc(VECTORS @ VECTORS.T, ["A", "A", "B", None])

        assert auc == pytest.approx((3 + 0.5) / 5)

    def test_cross_language_counts_only_pairs_across_languages(self):
        # Cross-language pairs: 0-1 same story (0.80); 0-3, 1-2, 2-3 not.
        auc = eval_clustering.pair_auc(
            VECTORS @ VECTORS.T,
            ["A", "A", "B", None],
            languages=["en", "hi", "en", "hi"],
            cross_language=True,
        )

        assert auc == pytest.approx((1 + 0.5) / 3)

    def test_no_same_story_pair_gives_no_auc(self):
        assert eval_clustering.pair_auc(VECTORS @ VECTORS.T, ["A", "B", None, None]) is None

    def test_unlabelled_items_never_pair_with_each_other(self):
        # Two one-offs are different stories even though both are None.
        auc = eval_clustering.pair_auc(
            np.array([[1.0, 0.9, 0.1], [0.9, 1.0, 0.1], [0.1, 0.1, 1.0]]), [None, None, None]
        )

        assert auc is None


class TestPartitionAgreement:
    def test_worked_example(self):
        # Truth: {0,1} {2,3} {4}. Predicted cluster {0,1,2}; 3 and 4 alone.
        agreement = eval_clustering.partition_agreement({7: [0, 1, 2]}, ["A", "A", "B", "B", None])

        # Predicted pairs 0-1 0-2 1-2, true pairs 0-1 2-3, one in common.
        assert agreement.precision == pytest.approx(1 / 3)
        assert agreement.recall == pytest.approx(1 / 2)
        assert agreement.f1 == pytest.approx(0.4)
        # ARI: index 1, expected 2*3/10, max (2+3)/2.
        assert agreement.adjusted_rand == pytest.approx((1 - 0.6) / (2.5 - 0.6))

    def test_perfect_partition(self):
        agreement = eval_clustering.partition_agreement(
            {0: [0, 1], 1: [2, 3]}, ["A", "A", "B", "B", None]
        )

        assert (agreement.precision, agreement.recall, agreement.f1) == (1.0, 1.0, 1.0)
        assert agreement.adjusted_rand == pytest.approx(1.0)

    def test_no_predicted_cluster_has_no_precision(self):
        agreement = eval_clustering.partition_agreement({}, ["A", "A", None])

        assert agreement.precision is None
        assert agreement.recall == 0.0
        assert agreement.f1 == 0.0


class TestSweep:
    def test_runs_the_analyst_clustering_at_each_threshold(self):
        # Two tight pairs, from different stories, far from each other.
        vectors = np.array([[1.0, 0.0], [0.99, 0.141], [0.0, 1.0], [0.141, 0.99]])
        vectors = vectors / np.linalg.norm(vectors, axis=1, keepdims=True)

        results = eval_clustering.sweep(
            vectors,
            ["A", "A", "B", "B"],
            source_ids=["s1", "s2", "s1", "s2"],
            thresholds=[0.9, 0.999],
        )

        at_090, at_0999 = results
        assert at_090.threshold == 0.9
        assert at_090.clusters == 2
        assert at_090.agreement.f1 == 1.0
        # Nothing is that similar, so no cluster forms.
        assert at_0999.clusters == 0
        assert at_0999.agreement.precision is None

    def test_each_threshold_is_run_once_per_seed_and_is_reproducible(self):
        rng = np.random.default_rng(7)
        base = rng.normal(size=(3, 16))
        vectors = np.vstack([b + rng.normal(0, 0.35, (6, 16)) for b in base])
        vectors = vectors / np.linalg.norm(vectors, axis=1, keepdims=True)
        stories = [f"s{i // 6}" for i in range(18)]
        sources = [f"src{i}" for i in range(18)]

        first = eval_clustering.sweep(
            vectors, stories, source_ids=sources, thresholds=[0.3], seeds=(0, 1, 2)
        )
        again = eval_clustering.sweep(
            vectors, stories, source_ids=sources, thresholds=[0.3], seeds=(0, 1, 2)
        )

        assert first == again
        (row,) = first
        assert row.seeds == 3
        assert row.f1_min <= row.agreement.f1

    def test_sweep_leaves_the_analyst_setting_as_it_found_it(self):
        from anveshak.analyst.settings import settings

        before = settings.clustering_similarity_threshold
        eval_clustering.sweep(
            VECTORS, ["A", "A", "B", "B"], source_ids=["a", "b", "c", "d"], thresholds=[0.1]
        )

        assert settings.clustering_similarity_threshold == before


def _write_golden(path):
    import json

    path.with_suffix(".topic.json").write_text(
        json.dumps({"name": "T", "keywords": ["k"]}), encoding="utf-8"
    )
    rows = [
        ("a1", "en", "A", True),
        ("a2", "hi", "A", True),
        ("b1", "en", "B", True),
        ("b2", "en", "B", True),
        ("c1", "en", "C", False),
        ("c2", "hi", "C", False),
    ]
    path.write_text(
        "\n".join(
            json.dumps(
                {
                    "title": text,
                    "text": text,
                    "relevant": relevant,
                    "language": language,
                    "story_id": story,
                    "source_id": f"src-{text}",
                }
            )
            for text, language, story, relevant in rows
        ),
        encoding="utf-8",
    )


TABLE = {
    "a1": [1, 0, 0],
    "a2": [0.99, 0.141, 0],
    "b1": [0, 1, 0],
    "b2": [0.141, 0.99, 0],
    "c1": [0, 0, 1],
    "c2": [0, 0.141, 0.99],
}


def _table_encode(seen: list[str]):
    def encode(texts):
        seen.extend(texts)
        vectors = np.asarray([TABLE[text] for text in texts], dtype=float)
        return vectors / np.linalg.norm(vectors, axis=1, keepdims=True)

    return encode


class TestRun:
    def _run(self, tmp_path, items: str, seen: list[str]) -> str:
        golden = tmp_path / "set.jsonl"
        _write_golden(golden)
        return eval_clustering.run(
            golden,
            model="fake",
            encode=_table_encode(seen),
            options=eval_clustering.eval_relevance.ScoringOptions(),
            chunker=None,
            max_seq_length=512,
            thresholds=[0.9],
            items=items,
        )

    def test_reports_auc_and_sweep_for_the_relevant_items_only(self, tmp_path):
        seen: list[str] = []

        output = self._run(tmp_path, "relevant", seen)

        assert not {"c1", "c2"} & set(seen)
        assert "items: 4 (relevant), stories with 2+ items: 2" in output
        assert "same-story pair AUC, all pairs: 1.000" in output
        # Cross-language pairs: a1-a2 same story, a2-b1 and a2-b2 not.
        assert "same-story pair AUC, cross-language pairs: 1.000" in output
        assert "best F1 1.000 at threshold 0.900" in output

    def test_all_items_brings_in_the_off_topic_stories(self, tmp_path):
        seen: list[str] = []

        output = self._run(tmp_path, "all", seen)

        assert {"c1", "c2"} <= set(seen)
        assert "items: 6 (all), stories with 2+ items: 3" in output
