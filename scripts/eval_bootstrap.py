#!/usr/bin/env python3
"""Bootstrap confidence intervals for the eval scripts.

A golden set is a sample of what could have been labelled, so every number
measured on it carries sampling noise. The bootstrap estimates that noise by
redrawing the set with replacement many times and recomputing the number on
each draw; the central 95% of the redrawn values is the interval.

The resampling unit is an input: a list of index groups, each drawn whole. The
relevance eval passes one group per item, so the interval reflects which items
happened to be labelled. The clustering eval passes one group per story, so
the items of a story stay together, as clustering sees them.

Two configurations are compared by a paired bootstrap: both statistics are
computed on the same resampled indices, so the interval describes their
difference rather than two independent noises. A change counts as real only
when the difference interval excludes zero.

The RNG is seeded, so a rerun gives the same interval.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

import numpy as np

# Scores the items at the given indices; None when this draw cannot be scored,
# such as a draw with no relevant item for average precision.
Statistic = Callable[[np.ndarray], float | None]

DEFAULT_CONFIDENCE = 0.95
DEFAULT_SEED = 0


@dataclass(frozen=True)
class Interval:
    low: float
    high: float
    confidence: float

    def excludes_zero(self) -> bool:
        return self.low > 0.0 or self.high < 0.0


@dataclass(frozen=True)
class Estimate:
    """A number measured on the full set, with its bootstrap interval."""

    value: float
    interval: Interval

    def format(self, *, signed: bool = False) -> str:
        spec = "+.3f" if signed else ".3f"
        percent = round(self.interval.confidence * 100)
        return (
            f"{self.value:{spec}} ({percent}% CI {self.interval.low:{spec}}"
            f" to {self.interval.high:{spec}})"
        )


@dataclass(frozen=True)
class SingleResult:
    estimate: Estimate
    # Draws that produced the interval, and draws dropped as unscorable.
    kept: int
    skipped: int


@dataclass(frozen=True)
class PairedResult:
    candidate: Estimate
    baseline: Estimate
    # Candidate minus baseline.
    difference: Estimate
    kept: int
    skipped: int


def item_units(count: int) -> list[list[int]]:
    """One unit per item: resampling draws items independently."""
    return [[index] for index in range(count)]


def bootstrap(
    units: Sequence[Sequence[int]],
    statistic: Statistic,
    *,
    resamples: int,
    seed: int = DEFAULT_SEED,
    confidence: float = DEFAULT_CONFIDENCE,
) -> SingleResult:
    """The statistic on the full set, and its percentile bootstrap interval."""
    point, draws, skipped = _resample([statistic], units, resamples, seed, confidence)
    return SingleResult(
        estimate=Estimate(point[0], _interval(draws[:, 0], confidence)),
        kept=len(draws),
        skipped=skipped,
    )


def paired_bootstrap(
    units: Sequence[Sequence[int]],
    candidate: Statistic,
    baseline: Statistic,
    *,
    resamples: int,
    seed: int = DEFAULT_SEED,
    confidence: float = DEFAULT_CONFIDENCE,
) -> PairedResult:
    """Both statistics and their difference (candidate minus baseline), on the same draws.

    A draw either statistic cannot score is dropped for both, so every
    remaining draw stays paired.
    """
    point, draws, skipped = _resample([candidate, baseline], units, resamples, seed, confidence)
    return PairedResult(
        candidate=Estimate(point[0], _interval(draws[:, 0], confidence)),
        baseline=Estimate(point[1], _interval(draws[:, 1], confidence)),
        difference=Estimate(point[0] - point[1], _interval(draws[:, 0] - draws[:, 1], confidence)),
        kept=len(draws),
        skipped=skipped,
    )


def _resample(
    statistics: Sequence[Statistic],
    units: Sequence[Sequence[int]],
    resamples: int,
    seed: int,
    confidence: float,
) -> tuple[list[float], np.ndarray, int]:
    """Point estimates, a (kept draws x statistics) array, and the skipped count."""
    if not units or any(len(unit) == 0 for unit in units):
        raise ValueError("bootstrap needs at least one unit, and every unit needs an item")
    if resamples < 1:
        raise ValueError(f"resamples must be at least 1, got {resamples}")
    if not 0.0 < confidence < 1.0:
        raise ValueError(f"confidence must be between 0 and 1, got {confidence}")

    groups = [np.asarray(unit, dtype=np.intp) for unit in units]
    point = [statistic(np.concatenate(groups)) for statistic in statistics]
    if any(value is None for value in point):
        raise ValueError("the statistic cannot be scored on the full set")

    rng = np.random.default_rng(seed)
    kept: list[list[float]] = []
    for _ in range(resamples):
        chosen = rng.integers(0, len(groups), size=len(groups))
        indices = np.concatenate([groups[i] for i in chosen])
        values = [statistic(indices) for statistic in statistics]
        if all(value is not None for value in values):
            kept.append([float(value) for value in values if value is not None])
    if not kept:
        raise ValueError("no resample could be scored")
    return (
        [float(value) for value in point if value is not None],
        np.asarray(kept),
        (resamples - len(kept)),
    )


def _interval(values: np.ndarray, confidence: float) -> Interval:
    tail = (1.0 - confidence) / 2
    low, high = np.quantile(values, [tail, 1.0 - tail])
    return Interval(low=float(low), high=float(high), confidence=confidence)
