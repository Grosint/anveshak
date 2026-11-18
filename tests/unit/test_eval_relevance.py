"""The relevance eval harness runs over the golden set, so it cannot rot.

The encoder is mocked: these tests check the harness and the fixture, not a
model. The real baseline is run inside the analyst container and recorded in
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
SCRIPT = ROOT / "scripts" / "eval_relevance.py"
GOLDEN = ROOT / "tests" / "fixtures" / "relevance" / "india_pakistan_border.jsonl"


def _load_script():
    spec = importlib.util.spec_from_file_location("eval_relevance", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    # dataclasses look the module up in sys.modules while building the class.
    sys.modules["eval_relevance"] = module
    spec.loader.exec_module(module)
    return module


eval_relevance = _load_script()


def _unit(vector: np.ndarray) -> np.ndarray:
    return vector / np.linalg.norm(vector)


def _fake_encoder(relevant_texts: set[str], seed: int = 0):
    """Relevant texts land near the first basis vector, the rest well away from it.

    The caller encodes the query as that basis vector. Each text gets a fixed
    vector, so the same text always scores the same.
    """
    rng = np.random.default_rng(seed)
    dim = 384
    query = np.zeros(dim)
    query[0] = 1.0
    cache: dict[str, np.ndarray] = {}

    def encode(texts: list[str]) -> np.ndarray:
        rows = []
        for text in texts:
            if text not in cache:
                if text in relevant_texts:
                    cache[text] = _unit(query * 3.0 + rng.normal(0, 0.05, dim))
                else:
                    cache[text] = _unit(query * 0.2 + rng.normal(0, 0.05, dim))
            rows.append(cache[text])
        return np.asarray(rows)

    return encode


class TestGoldenSet:
    def test_every_item_is_labelled_and_both_labels_occur(self):
        topic, items = eval_relevance.load_golden(GOLDEN)

        assert topic.name == "India Pakistan Border Tension"
        assert "BSF" in topic.keywords
        assert len(items) >= 50
        labels = {item.relevant for item in items}
        assert labels == {True, False}
        assert all(item.text.strip() for item in items)


class TestEvaluate:
    def test_worked_example(self):
        """Scores 0.5, 0.4 relevant; 0.45, 0.2, 0.1 not."""
        scores = [0.5, 0.45, 0.4, 0.2, 0.1]
        labels = [True, False, True, False, False]

        evaluation = eval_relevance.evaluate(scores, labels, cutoffs=[0.3, 0.42, 0.6])

        at_030, at_042, at_060 = evaluation.rows
        assert (at_030.passing, at_030.true_positives) == (3, 2)
        assert at_030.precision == pytest.approx(2 / 3)
        assert at_030.recall == 1.0
        assert (at_042.passing, at_042.precision, at_042.recall) == (2, 0.5, 0.5)
        assert (at_060.passing, at_060.precision, at_060.recall) == (0, None, 0.0)
        # Relevant items at ranks 1 and 3: (1/1 + 2/3) / 2.
        assert evaluation.average_precision == pytest.approx(5 / 6)
        assert evaluation.gap == pytest.approx(0.4 - 0.45)

    def test_refuses_a_set_with_one_label(self):
        with pytest.raises(ValueError):
            eval_relevance.evaluate([0.1, 0.2], [True, True])


class TestRun:
    def test_runs_over_the_golden_set_with_a_mocked_encoder(self):
        topic, items = eval_relevance.load_golden(GOLDEN)
        relevant = {item.text for item in items if item.relevant}
        query = eval_relevance.QUERY_BUILDERS["joined"](topic)

        def encode(texts: list[str]) -> np.ndarray:
            if texts == [query]:
                vector = np.zeros(384)
                vector[0] = 1.0
                return vector[None, :]
            return inner(texts)

        inner = _fake_encoder(relevant)

        output = eval_relevance.run(GOLDEN, model="fake", query_builder="joined", encode=encode)

        assert "model: fake" in output
        assert f"query: {query}" in output
        assert f"items: {len(items)}, relevant: {len(relevant)}" in output
        # The fake encoder separates the labels perfectly.
        assert "average precision: 1.000" in output
        assert "calibration rule" in output
        assert "0.350" in output
