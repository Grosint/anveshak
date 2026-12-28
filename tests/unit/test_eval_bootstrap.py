"""The bootstrap the eval scripts put confidence intervals on their numbers with.

The relevance eval resamples items and the clustering eval resamples stories,
so the helper takes the resampling unit as an input: a list of index groups,
each drawn whole.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import numpy as np
import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "eval_bootstrap.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("eval_bootstrap", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["eval_bootstrap"] = module
    spec.loader.exec_module(module)
    return module


eval_bootstrap = _load_script()


def _mean_of(values):
    data = np.asarray(values, dtype=float)
    return lambda indices: float(data[indices].mean())


class TestPairedBootstrap:
    def test_both_statistics_see_the_same_resampled_indices(self):
        seen_a: list[list[int]] = []
        seen_b: list[list[int]] = []

        def record(into):
            def statistic(indices):
                into.append(indices.tolist())
                return 0.0

            return statistic

        eval_bootstrap.paired_bootstrap(
            eval_bootstrap.item_units(20), record(seen_a), record(seen_b), resamples=50, seed=3
        )

        # The first call of each is the point estimate on the full set.
        assert seen_a[0] == list(range(20))
        assert seen_a == seen_b
        assert len(seen_a) == 51
        # The resamples differ from each other, so the indices are drawn, not fixed.
        assert len({tuple(indices) for indices in seen_a[1:]}) > 1

    def test_a_unit_of_several_items_is_drawn_whole(self):
        units = [[0, 1, 2], [3], [4, 5]]
        seen: list[list[int]] = []

        def statistic(indices):
            seen.append(indices.tolist())
            return 0.0

        eval_bootstrap.bootstrap(units, statistic, resamples=30, seed=0)

        for indices in seen[1:]:
            # Every draw is a concatenation of whole units, as many as there are units.
            pieces, rest = [], list(indices)
            while rest:
                unit = next(u for u in units if rest[: len(u)] == u)
                pieces.append(unit)
                rest = rest[len(unit) :]
            assert len(pieces) == len(units)

    def test_identical_statistics_give_a_difference_of_exactly_zero(self):
        statistic = _mean_of(np.random.default_rng(1).normal(size=40))

        result = eval_bootstrap.paired_bootstrap(
            eval_bootstrap.item_units(40), statistic, statistic, resamples=200, seed=0
        )

        assert result.difference.value == 0.0
        assert (result.difference.interval.low, result.difference.interval.high) == (0.0, 0.0)
        assert not result.difference.interval.excludes_zero()

    def test_a_consistent_gap_gives_a_difference_interval_that_excludes_zero(self):
        base = np.random.default_rng(2).normal(size=40)

        result = eval_bootstrap.paired_bootstrap(
            eval_bootstrap.item_units(40),
            _mean_of(base + 1.0),
            _mean_of(base),
            resamples=200,
            seed=0,
        )

        # Paired, the noise in `base` cancels: every resample differs by exactly 1.
        assert result.difference.value == pytest.approx(1.0)
        assert result.difference.interval.low == pytest.approx(1.0)
        assert result.difference.interval.excludes_zero()
        assert (
            result.candidate.interval.low < result.candidate.value < result.candidate.interval.high
        )

    def test_the_same_seed_gives_the_same_interval(self):
        statistic = _mean_of(np.random.default_rng(4).normal(size=30))
        units = eval_bootstrap.item_units(30)

        first = eval_bootstrap.bootstrap(units, statistic, resamples=100, seed=7)
        again = eval_bootstrap.bootstrap(units, statistic, resamples=100, seed=7)
        other = eval_bootstrap.bootstrap(units, statistic, resamples=100, seed=8)

        assert first == again
        assert first.estimate.interval != other.estimate.interval
        assert (first.kept, first.skipped) == (100, 0)

    def test_the_interval_is_the_central_95_percent_of_the_resampled_values(self):
        # Statistic ignores the data and returns its call number: 0 (the point
        # estimate), then 1 to 100 for the resamples.
        calls = iter(range(101))

        estimate = eval_bootstrap.bootstrap(
            eval_bootstrap.item_units(5), lambda _indices: float(next(calls)), resamples=100, seed=0
        ).estimate

        assert estimate.value == 0.0
        assert estimate.interval.confidence == 0.95
        assert estimate.interval.low == pytest.approx(np.quantile(np.arange(1, 101), 0.025))
        assert estimate.interval.high == pytest.approx(np.quantile(np.arange(1, 101), 0.975))

    def test_a_resample_either_statistic_cannot_score_is_dropped_from_both(self):
        calls = iter(range(1000))

        def sometimes(_indices):
            number = next(calls)
            return None if number in (3, 5) else 1.0

        result = eval_bootstrap.paired_bootstrap(
            eval_bootstrap.item_units(5), sometimes, lambda _indices: 0.0, resamples=10, seed=0
        )

        assert (result.kept, result.skipped) == (8, 2)
        assert result.difference.value == 1.0

    def test_a_point_estimate_that_cannot_be_scored_is_refused(self):
        with pytest.raises(ValueError, match="full set"):
            eval_bootstrap.bootstrap(
                eval_bootstrap.item_units(5), lambda _indices: None, resamples=10, seed=0
            )

    def test_every_resample_unscorable_is_refused(self):
        calls = iter(range(1000))

        def only_first(_indices):
            return 1.0 if next(calls) == 0 else None

        with pytest.raises(ValueError, match="no resample"):
            eval_bootstrap.bootstrap(eval_bootstrap.item_units(5), only_first, resamples=10, seed=0)

    @pytest.mark.parametrize(
        ("units", "resamples", "confidence"),
        [([], 10, 0.95), ([[0], []], 10, 0.95), ([[0]], 0, 0.95), ([[0]], 10, 1.0)],
    )
    def test_invalid_parameters_are_refused(self, units, resamples, confidence):
        with pytest.raises(ValueError):
            eval_bootstrap.bootstrap(
                units, lambda _indices: 0.0, resamples=resamples, seed=0, confidence=confidence
            )


class TestFormat:
    def test_estimate_prints_with_its_interval(self):
        interval = eval_bootstrap.Interval(low=0.59, high=0.7712, confidence=0.95)

        assert eval_bootstrap.Estimate(0.683, interval).format() == (
            "0.683 (95% CI 0.590 to 0.771)"
        )
        assert eval_bootstrap.Estimate(0.044, interval).format(signed=True) == (
            "+0.044 (95% CI +0.590 to +0.771)"
        )
