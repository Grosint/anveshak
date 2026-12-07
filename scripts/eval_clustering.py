#!/usr/bin/env python3
"""Measure how well an embedding separates and clusters stories.

Reads a golden set whose items carry a "story_id" (items reporting the same
real-world story share one; a one-off has none), embeds the relevant items
(or, with --items all, every item) the way the analyst would store them, and
reports:

- pair separation: ROC AUC of same-story against different-story similarity, over
  all pairs and over cross-language pairs only;
- clustering: the analyst's own find_narrative_clusters over a sweep of
  similarity thresholds, scored against story_id by pairwise precision,
  recall and F1, and by adjusted Rand index.

Best pairwise F1 carries a 95% bootstrap confidence interval. A draw resamples
stories, not items: each drawn story brings all its items, and an item with no
story_id is a story of one. The clustering runs once on the full set; a draw
re-scores those partitions on the items it holds, so the interval reflects
which stories happened to be labelled. The RNG is seeded (--resamples, --seed).
Any --baseline-* flag clusters with a second configuration and prints its best
F1, its F1 at the live threshold, and the paired interval of the difference:
both configurations are scored on the same resampled stories. A baseline flag
left out takes its default, not the candidate's value.

Clustering runs on the similarity the analyst clusters on: cosine blended
with entity MinHash overlap, (1 - w) * cosine + w * entity Jaccard. Each item's
fingerprint comes from the analyst's own NER and MinHash, over the same text
the item is embedded from, and an item with no entity is scored on cosine
alone, as in production. --entity-blend-weight sets w and defaults to the
analyst's ENTITY_BLEND_WEIGHT; 0 is cosine-only clustering, which is what this
eval measured up to issue #107. The pair AUC reads the same blended matrix.
The analyst's live CLUSTERING_SIMILARITY_THRESHOLD is always swept, and its F1
and recall are printed next to the best row, so a live threshold in the wrong
place shows. The report names the blend weight, NER model, MinHash
permutations, live threshold, Leiden seeds and bootstrap draws (ADR 0009).

Runs inside the analyst container, next to eval_relevance.py and eval_bootstrap.py:

    docker cp scripts/eval_relevance.py anveshak-analyse-worker-1:/tmp/
    docker cp scripts/eval_bootstrap.py anveshak-analyse-worker-1:/tmp/
    docker cp scripts/eval_clustering.py anveshak-analyse-worker-1:/tmp/
    docker cp tests/fixtures/relevance anveshak-analyse-worker-1:/tmp/relevance
    docker exec anveshak-analyse-worker-1 python -I /tmp/eval_clustering.py \\
        /tmp/relevance/india_pakistan_border_fulltext.jsonl \\
        --model intfloat/multilingual-e5-small --max-seq-length 512 --item-prefix "query: "
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import sys
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from math import comb, isclose
from pathlib import Path
from typing import Any

import numpy as np

# `python -I` leaves the script's directory off sys.path; the sibling module
# lives there and nowhere else.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import eval_bootstrap  # noqa: E402
import eval_relevance  # noqa: E402

ITEM_SCOPES = ("relevant", "all")
# Leiden starts from a random partition, so one run can flip a borderline
# community. Each threshold is run once per seed and the results averaged.
DEFAULT_SEEDS = (0, 1, 2, 3, 4)
# 0.40 to 0.975: MiniLM cosines peak near 0.7, e5 cosines sit in a high band near 0.9.
DEFAULT_THRESHOLDS = tuple(round(0.40 + 0.025 * i, 3) for i in range(24))
# Clustering runs once per configuration; a draw only re-scores those
# partitions, which costs well under a millisecond, so many draws are cheap.
DEFAULT_RESAMPLES = 10_000


@dataclass(frozen=True)
class Agreement:
    precision: float | None
    recall: float
    f1: float
    adjusted_rand: float


@dataclass(frozen=True)
class SweepRow:
    """One threshold, averaged over the Leiden seeds it was run with."""

    threshold: float
    clusters: float
    clustered_items: float
    agreement: Agreement
    seeds: int
    f1_min: float


def _story_labels(story_ids: Sequence[str | None]) -> list[str]:
    """Each one-off (None) becomes its own story, so two one-offs never match."""
    return [sid if sid is not None else f"\0one-off-{i}" for i, sid in enumerate(story_ids)]


def story_units(story_ids: Sequence[str | None]) -> list[list[int]]:
    """The resampling units of the clustering bootstrap: one per story, holding all its items.

    A one-off (None) is a story of one item.
    """
    units: dict[str, list[int]] = {}
    for index, label in enumerate(_story_labels(story_ids)):
        units.setdefault(label, []).append(index)
    return list(units.values())


def pair_auc(
    similarity: np.ndarray,
    story_ids: Sequence[str | None],
    *,
    languages: Sequence[str | None] | None = None,
    cross_language: bool = False,
) -> float | None:
    """Probability a same-story pair scores above a different-story pair; ties count half.

    None when there is no same-story pair or no different-story pair to compare.
    """
    labels = _story_labels(story_ids)
    if cross_language and languages is None:
        raise ValueError("cross_language needs languages")
    langs = list(languages) if languages is not None else [None] * len(labels)
    positives, negatives = [], []
    n = len(labels)
    for i in range(n):
        for j in range(i + 1, n):
            if cross_language and langs[i] == langs[j]:
                continue
            (positives if labels[i] == labels[j] else negatives).append(similarity[i, j])
    if not positives or not negatives:
        return None
    pos = np.asarray(positives)[:, None]
    neg = np.asarray(negatives)[None, :]
    wins = (pos > neg).sum() + 0.5 * (pos == neg).sum()
    return float(wins / (pos.size * neg.size))


def _pairs_within(labels: Sequence[object]) -> int:
    return sum(comb(count, 2) for count in Counter(labels).values())


def partition_agreement(
    groups: Mapping[int, Sequence[int]], story_ids: Sequence[str | None]
) -> Agreement:
    """Pairwise precision, recall, F1 and adjusted Rand index against story_id.

    An item in no predicted group is a singleton, as the analyst leaves it.
    """
    truth = _story_labels(story_ids)
    predicted: list[object] = [("alone", i) for i in range(len(truth))]
    for label, members in groups.items():
        for index in members:
            predicted[index] = ("cluster", label)

    predicted_pairs = _pairs_within(predicted)
    true_pairs = _pairs_within(truth)
    both = _pairs_within(list(zip(truth, predicted, strict=True)))

    precision = both / predicted_pairs if predicted_pairs else None
    recall = both / true_pairs if true_pairs else 0.0
    f1 = 2 * both / (predicted_pairs + true_pairs) if predicted_pairs + true_pairs else 0.0

    expected = true_pairs * predicted_pairs / comb(len(truth), 2) if len(truth) > 1 else 0.0
    maximum = (true_pairs + predicted_pairs) / 2
    adjusted_rand = 1.0 if maximum == expected else (both - expected) / (maximum - expected)
    return Agreement(precision=precision, recall=recall, f1=f1, adjusted_rand=adjusted_rand)


@contextlib.contextmanager
def _analyst_setting(name: str, value: float) -> Iterator[None]:
    """Set one of the analyst's settings for the block, and put it back after."""
    from anveshak.analyst.settings import settings

    before = getattr(settings, name)
    setattr(settings, name, value)
    try:
        yield
    finally:
        setattr(settings, name, before)


@contextlib.contextmanager
def _leiden_seed(seed: int) -> Iterator[None]:
    """Pin the seed of the Leiden run inside the analyst's find_narrative_clusters."""
    import leidenalg

    original = leidenalg.find_partition
    leidenalg.find_partition = functools.partial(original, seed=seed)
    try:
        yield
    finally:
        leidenalg.find_partition = original


def _mean_agreement(runs: Sequence[Agreement]) -> Agreement:
    precisions = [run.precision for run in runs if run.precision is not None]
    return Agreement(
        precision=float(np.mean(precisions)) if precisions else None,
        recall=float(np.mean([run.recall for run in runs])),
        f1=float(np.mean([run.f1 for run in runs])),
        adjusted_rand=float(np.mean([run.adjusted_rand for run in runs])),
    )


# NER as the analyst runs it: (text, language) to the text of every entity found.
EntityTexts = Callable[[str, str], list[str]]


@dataclass(frozen=True)
class NER:
    """The entity recogniser fingerprints are built from, and the name the run record gives it."""

    name: str
    entity_texts: EntityTexts


def analyst_ner() -> NER:
    """The analyst's own spaCy NER, loaded as its worker loads it at startup."""
    from anveshak.analyst import nlp
    from anveshak.analyst.settings import settings

    if not nlp.is_model_loaded("en"):
        nlp.load_models()
    from spacy.util import get_package_version

    model = settings.spacy_en_model
    version = get_package_version(model)

    def entity_texts(text: str, language: str) -> list[str]:
        # The analyst skips NER when no model reads the language, so an
        # untranslated item in another language has no entities, and no
        # fingerprint, rather than English NER run over its script.
        if not nlp.is_model_loaded(language):
            return []
        return [entity.entity_text for entity in nlp.parse_entities(text, language)]

    return NER(name=f"{model} {version or '(version unknown)'}", entity_texts=entity_texts)


def entity_fingerprints(
    items: Sequence[eval_relevance.GoldenItem], *, text: str, ner: NER
) -> list[list[int] | None]:
    """Each item's entity MinHash, as the analyst stores it in content_items.entity_minhash.

    NER reads the same text the item is embedded from. A translation is
    English, so it is read as English, as the analyst does; an original keeps
    its own language. The analyst runs NER on each translated chunk and pools
    the entities, where this runs it on the whole stored translation at once.
    An item with no entity has no fingerprint (None), and the analyst then
    scores its pairs on cosine alone.
    """
    from anveshak.analyst.entity_minhash import compute_entity_minhash
    from anveshak.analyst.settings import settings

    out = []
    for item in items:
        translated = text == "translation" and bool(item.translated_text)
        language = "en" if translated else (item.language or "en")
        entities = ner.entity_texts(eval_relevance.item_text(item, text), language)
        out.append(compute_entity_minhash(entities, settings.minhash_num_perm))
    return out


@dataclass(frozen=True)
class ClusterRuns:
    """The analyst's clustering of one set of items, at each threshold and Leiden seed.

    partitions[t][s] is the partition at thresholds[t] with seeds[s]: cluster
    label to the indices of its items. similarity is the matrix the analyst
    clustered on, from its own _compute_blended_similarity at
    entity_blend_weight; the pair AUC reads the same matrix.
    """

    thresholds: tuple[float, ...]
    seeds: tuple[int, ...]
    partitions: tuple[tuple[Mapping[int, Sequence[int]], ...], ...]
    # An array has no single truth value, so it takes no part in ==.
    similarity: np.ndarray = field(compare=False)
    entity_blend_weight: float = 0.0


def run_clustering(
    vectors: np.ndarray,
    *,
    source_ids: Sequence[str],
    fingerprints: Sequence[list[int] | None] | None = None,
    entity_blend_weight: float = 0.0,
    thresholds: Sequence[float] = DEFAULT_THRESHOLDS,
    seeds: Sequence[int] = DEFAULT_SEEDS,
) -> ClusterRuns:
    """Run the analyst's find_narrative_clusters at each threshold, once per seed.

    Each item carries its entity MinHash fingerprint, or None when it has no
    entity, and the analyst blends it in at entity_blend_weight. Weight 0 is
    cosine-only clustering, whatever the fingerprints.
    """
    from anveshak.analyst.clustering import (
        EmbeddingRow,
        _compute_blended_similarity,
        find_narrative_clusters,
    )

    if fingerprints is None:
        if entity_blend_weight > 0:
            raise ValueError("an entity blend weight above 0 needs the items' fingerprints")
        fingerprints = [None] * len(vectors)
    rows = [
        EmbeddingRow(
            content_item_id=str(index), vector=vector, source_id=source, entity_minhash=minhash
        )
        for index, (vector, source, minhash) in enumerate(
            zip(vectors, source_ids, fingerprints, strict=True)
        )
    ]
    partitions = []
    with _analyst_setting("entity_blend_weight", entity_blend_weight):
        similarity = _compute_blended_similarity(rows)
        for threshold in thresholds:
            at_threshold = []
            for seed in seeds:
                with (
                    _analyst_setting("clustering_similarity_threshold", threshold),
                    _leiden_seed(seed),
                ):
                    partition, _edges = find_narrative_clusters(rows)
                at_threshold.append(partition)
            partitions.append(tuple(at_threshold))
    return ClusterRuns(
        thresholds=tuple(thresholds),
        seeds=tuple(seeds),
        partitions=tuple(partitions),
        similarity=similarity,
        entity_blend_weight=entity_blend_weight,
    )


def sweep_rows(runs: ClusterRuns, story_ids: Sequence[str | None]) -> list[SweepRow]:
    """One row per threshold, its agreement averaged over the seeds."""
    results = []
    for threshold, at_threshold in zip(runs.thresholds, runs.partitions, strict=True):
        agreements = [partition_agreement(partition, story_ids) for partition in at_threshold]
        results.append(
            SweepRow(
                threshold=threshold,
                clusters=float(np.mean([len(partition) for partition in at_threshold])),
                clustered_items=float(
                    np.mean(
                        [
                            sum(len(members) for members in partition.values())
                            for partition in at_threshold
                        ]
                    )
                ),
                agreement=_mean_agreement(agreements),
                seeds=len(at_threshold),
                f1_min=min(agreement.f1 for agreement in agreements),
            )
        )
    return results


def sweep(
    vectors: np.ndarray,
    story_ids: Sequence[str | None],
    *,
    source_ids: Sequence[str],
    thresholds: Sequence[float] = DEFAULT_THRESHOLDS,
    seeds: Sequence[int] = DEFAULT_SEEDS,
) -> list[SweepRow]:
    """Run the analyst's find_narrative_clusters at each similarity threshold."""
    runs = run_clustering(vectors, source_ids=source_ids, thresholds=thresholds, seeds=seeds)
    return sweep_rows(runs, story_ids)


def _dense(codes: np.ndarray) -> np.ndarray:
    return np.unique(codes, return_inverse=True)[1].reshape(-1)


class _CellPairs:
    """Weighted same-cell pair counts, for many partitions of the same items at once.

    Partition p puts item i in cell codes[p, i]. With item weights w, a cell
    holding weight W and squared weight Q holds (W*W - Q) / 2 pairs: every pair
    of distinct items, an item drawn k times counting k times, and no item
    paired with a copy of itself.
    """

    def __init__(self, codes: np.ndarray) -> None:
        partitions, items = codes.shape
        dense = [_dense(row) for row in codes]
        sizes = np.array([row.max() + 1 for row in dense])
        offsets = np.concatenate([[0], np.cumsum(sizes)[:-1]])
        self._flat = np.concatenate([row + offset for row, offset in zip(dense, offsets)])
        self._cell_partition = np.repeat(np.arange(partitions), sizes)
        self._cells = int(sizes.sum())
        self._partitions = partitions
        self._items = items

    def count(self, weights: np.ndarray) -> np.ndarray:
        tiled = np.tile(weights, self._partitions)
        mass = np.bincount(self._flat, weights=tiled, minlength=self._cells)
        squares = np.bincount(self._flat, weights=tiled * tiled, minlength=self._cells)
        pairs = (mass * mass - squares) / 2
        return np.bincount(self._cell_partition, weights=pairs, minlength=self._partitions)


def best_f1_statistic(
    runs: ClusterRuns, story_ids: Sequence[str | None]
) -> eval_bootstrap.Statistic:
    """Best pairwise F1 of the given clustering, scored on the items a draw holds.

    The partitions are fixed: a draw re-scores them on its items, each item
    weighted by how often it was drawn, rather than clustering the draw again.
    F1 is averaged over the seeds at each threshold and the best threshold is
    taken, as on the full set, so the full set gives the sweep's best F1. Each
    draw picks its own best threshold: the interval is of best F1, the number
    the ADR 0007 gate reads, not of F1 at the full set's best threshold.
    """
    items = len(story_ids)
    stories: dict[str, int] = {}
    truth = np.array(
        [stories.setdefault(label, len(stories)) for label in _story_labels(story_ids)]
    )
    predicted = []
    for at_threshold in runs.partitions:
        for partition in at_threshold:
            # Codes below `items` are items alone; a cluster takes a code above.
            codes = np.arange(items)
            for ordinal, members in enumerate(partition.values()):
                codes[list(members)] = items + ordinal
            predicted.append(codes)
    predicted_codes = np.asarray(predicted).reshape(-1, items)
    joint = predicted_codes * items + truth[None, :]
    true_cells = _CellPairs(truth[None, :])
    predicted_cells = _CellPairs(predicted_codes)
    joint_cells = _CellPairs(joint)
    shape = (len(runs.thresholds), len(runs.seeds))

    def statistic(indices: np.ndarray) -> float:
        weights = np.bincount(indices, minlength=items).astype(np.float64)
        true_pairs = true_cells.count(weights)[0]
        predicted_pairs = predicted_cells.count(weights)
        both = joint_cells.count(weights)
        total = predicted_pairs + true_pairs
        f1 = np.divide(2 * both, total, out=np.zeros_like(both), where=total > 0)
        return float(f1.reshape(shape).mean(axis=1).max())

    return statistic


_fmt = eval_relevance.fmt_score


@dataclass(frozen=True)
class ClusterConfiguration:
    """One way of clustering the golden set: how items are embedded, and the entity blend."""

    embedding: eval_relevance.Configuration
    entity_blend_weight: float

    @property
    def blends_entities(self) -> bool:
        """Whether entity overlap enters the similarity, so fingerprints are needed."""
        return self.entity_blend_weight > 0


@dataclass(frozen=True)
class Clustered:
    """One configuration's clustering of the chosen items, before any resampling.

    live_threshold is the analyst's clustering_similarity_threshold, always one
    of the thresholds swept.
    """

    header: tuple[str, ...]
    runs: ClusterRuns
    rows: tuple[SweepRow, ...]
    auc_all: float | None
    auc_cross: float | None
    live_threshold: float

    @property
    def best(self) -> SweepRow:
        return _best_row(self.rows)

    def __post_init__(self) -> None:
        if not any(isclose(row.threshold, self.live_threshold) for row in self.rows):
            raise ValueError(f"live threshold {self.live_threshold} was not swept")

    @property
    def live(self) -> SweepRow:
        return next(row for row in self.rows if isclose(row.threshold, self.live_threshold))


@dataclass(frozen=True)
class Comparison:
    """The baseline's best F1, and the candidate's best F1 minus it, on the same draws."""

    baseline: Clustered
    best_f1: eval_bootstrap.Estimate
    difference: eval_bootstrap.Estimate


@dataclass(frozen=True)
class BootstrapRun:
    """How the intervals were drawn: whole stories resampled with replacement."""

    resamples: int
    seed: int


@dataclass(frozen=True)
class RunRecord:
    """What the run was measured with that no single configuration owns (ADR 0009).

    ner is the NER model name, None when no configuration blends entities in.
    """

    live_threshold: float
    ner: str | None
    minhash_num_perm: int
    seeds: tuple[int, ...]


def _best_row(rows: Sequence[SweepRow]) -> SweepRow:
    return max(rows, key=lambda row: (row.agreement.f1, row.threshold))


def _live_line(clustered: Clustered, label: str = "") -> str:
    live = clustered.live
    return (
        f"{label}live threshold {live.threshold:.3f}: F1 {live.agreement.f1:.3f},"
        f" recall {live.agreement.recall:.3f}"
    )


def render(
    *,
    candidate: Clustered,
    items: int,
    scope: str,
    stories: int,
    best_f1: eval_bootstrap.Estimate,
    bootstrap: BootstrapRun,
    record: RunRecord,
    comparison: Comparison | None = None,
) -> str:
    """The report for the candidate; a baseline contributes its best F1, its F1 at
    the live threshold, and the difference.

    The pair AUCs and the sweep table are the candidate's.
    """
    rows = candidate.rows
    fingerprints = (
        f"NER {record.ner}, MinHash {record.minhash_num_perm} permutations"
        if record.ner is not None
        else f"none, cosine only (MinHash {record.minhash_num_perm} permutations, NER not run)"
    )
    lines = [
        *candidate.header,
        *(f"baseline {line}" for line in (comparison.baseline.header if comparison else ())),
        f"entity fingerprints: {fingerprints}",
        f"live clustering threshold: {record.live_threshold:.3f}",
        f"Leiden seeds: {', '.join(str(seed) for seed in record.seeds)}",
        f"items: {items} ({scope}), stories with 2+ items: {stories}",
        f"same-story pair AUC, all pairs: {_fmt(candidate.auc_all)}",
        f"same-story pair AUC, cross-language pairs: {_fmt(candidate.auc_cross)}",
        "",
        f"clustering averaged over {rows[0].seeds} Leiden seeds" if rows else "",
        "threshold  clusters  clustered  precision  recall     F1  F1 min    ARI",
    ]
    for row in rows:
        a = row.agreement
        marker = "  live" if isclose(row.threshold, candidate.live_threshold) else ""
        lines.append(
            f"{row.threshold:9.3f}  {row.clusters:8.1f}  {row.clustered_items:9.1f}"
            f"  {_fmt(a.precision):>9}  {a.recall:6.3f}  {a.f1:5.3f}  {row.f1_min:6.3f}"
            f"  {a.adjusted_rand:+.3f}{marker}"
        )
    best = candidate.best
    lines += [
        "",
        f"best F1 {best_f1.format()} at threshold {best.threshold:.3f}"
        f" (ARI {best.agreement.adjusted_rand:+.3f})",
        _live_line(candidate),
    ]
    if comparison is not None:
        difference = comparison.difference
        verdict = "excludes" if difference.interval.excludes_zero() else "includes"
        lines += [
            f"baseline best F1 {comparison.best_f1.format()}"
            f" at threshold {comparison.baseline.best.threshold:.3f}",
            _live_line(comparison.baseline, "baseline "),
            f"best F1 difference (candidate - baseline): {difference.format(signed=True)},"
            f" interval {verdict} zero",
        ]
    paired = " paired" if comparison is not None else ""
    lines.append(
        f"bootstrap: {bootstrap.resamples}{paired} resamples of stories, seed {bootstrap.seed}"
    )
    return "\n".join(lines)


def describe(configuration: ClusterConfiguration) -> tuple[str, ...]:
    """The lines that say which configuration a result belongs to.

    Clustering embeds items only, so there is no query or query prefix to name.
    """
    embedding = configuration.embedding
    tokens = "model default" if embedding.max_seq_length is None else str(embedding.max_seq_length)
    options = embedding.options
    return (
        f"model: {embedding.model}",
        f"max tokens: {tokens}, text: {options.text}, scoring: {options.scoring}",
        f"item prefix: {options.passage_prefix!r}",
        f"entity blend weight: {configuration.entity_blend_weight}",
    )


def _cluster(
    configuration: ClusterConfiguration,
    chosen: Sequence[eval_relevance.GoldenItem],
    *,
    thresholds: Sequence[float],
    seeds: Sequence[int],
    live_threshold: float,
    ner: Callable[[], NER],
) -> Clustered:
    embedding = configuration.embedding
    vectors = eval_relevance.item_vectors(
        chosen, embedding.encode, options=embedding.options, chunker=embedding.chunker
    )
    story_ids = [item.story_id for item in chosen]
    weight = configuration.entity_blend_weight
    runs = run_clustering(
        vectors,
        source_ids=[str(item.source_id) for item in chosen],
        fingerprints=(
            entity_fingerprints(chosen, text=embedding.options.text, ner=ner())
            if configuration.blends_entities
            else None
        ),
        entity_blend_weight=weight,
        thresholds=thresholds,
        seeds=seeds,
    )
    return Clustered(
        header=describe(configuration),
        runs=runs,
        rows=tuple(sweep_rows(runs, story_ids)),
        auc_all=pair_auc(runs.similarity, story_ids),
        auc_cross=pair_auc(
            runs.similarity,
            story_ids,
            languages=[item.language for item in chosen],
            cross_language=True,
        ),
        live_threshold=live_threshold,
    )


def with_live_threshold(thresholds: Sequence[float], live: float) -> tuple[float, ...]:
    """The sweep's thresholds, with the analyst's live one added if it is not among them."""
    if any(isclose(threshold, live) for threshold in thresholds):
        return tuple(thresholds)
    return tuple(sorted([*thresholds, live]))


def run(
    golden: Path,
    candidate: ClusterConfiguration,
    *,
    baseline: ClusterConfiguration | None = None,
    thresholds: Sequence[float] = DEFAULT_THRESHOLDS,
    seeds: Sequence[int] = DEFAULT_SEEDS,
    items: str = "relevant",
    resamples: int = DEFAULT_RESAMPLES,
    seed: int = eval_bootstrap.DEFAULT_SEED,
    ner: NER | None = None,
) -> str:
    """Cluster the relevant items, as the analyst does after its relevance gate,
    or all items, which brings in the off-topic stories as well.

    Best pairwise F1 carries a bootstrap interval over whole stories. With
    `baseline`, both configurations are scored on the same resampled stories,
    and the difference gets its own interval. The analyst's live threshold is
    always swept, and its F1 and recall are reported next to the best.

    ner builds the fingerprints of a configuration that blends entities in;
    left out, the analyst's own NER is loaded, and only if one does.
    """
    from anveshak.analyst.settings import settings

    if items not in ITEM_SCOPES:
        raise ValueError(f"items must be one of {ITEM_SCOPES}, got {items!r}")
    scope = items
    _topic, all_items = eval_relevance.load_golden(golden)
    chosen = [item for item in all_items if item.relevant or scope == "all"]
    if any(item.source_id is None for item in chosen):
        raise ValueError("every clustered item needs a source_id")
    story_ids = [item.story_id for item in chosen]
    stories = sum(1 for count in Counter(s for s in story_ids if s).values() if count >= 2)
    units = story_units(story_ids)
    live_threshold = settings.clustering_similarity_threshold
    swept = with_live_threshold(thresholds, live_threshold)
    # Loaded at most once, and only when a configuration blends entities in.
    load_ner = (lambda: ner) if ner is not None else functools.cache(analyst_ner)

    def cluster(configuration: ClusterConfiguration) -> Clustered:
        return _cluster(
            configuration,
            chosen,
            thresholds=swept,
            seeds=seeds,
            live_threshold=live_threshold,
            ner=load_ner,
        )

    clustered = cluster(candidate)
    statistic = best_f1_statistic(clustered.runs, story_ids)
    comparison = None
    if baseline is None:
        best_f1 = eval_bootstrap.bootstrap(
            units, statistic, resamples=resamples, seed=seed
        ).estimate
    else:
        other = cluster(baseline)
        paired = eval_bootstrap.paired_bootstrap(
            units,
            statistic,
            best_f1_statistic(other.runs, story_ids),
            resamples=resamples,
            seed=seed,
        )
        best_f1 = paired.candidate
        comparison = Comparison(
            baseline=other, best_f1=paired.baseline, difference=paired.difference
        )
    blended = candidate.blends_entities or (baseline is not None and baseline.blends_entities)
    return render(
        candidate=clustered,
        items=len(chosen),
        scope=scope,
        stories=stories,
        best_f1=best_f1,
        bootstrap=BootstrapRun(resamples=resamples, seed=seed),
        record=RunRecord(
            live_threshold=live_threshold,
            ner=load_ner().name if blended else None,
            minhash_num_perm=settings.minhash_num_perm,
            seeds=tuple(seeds),
        ),
        comparison=comparison,
    )


# Flag defaults, shared by the candidate's flags and the baseline's.
_FLAG_DEFAULTS = {"item_prefix": "", "text": "original", "scoring": "whole"}
# Every flag _add_configuration_flags adds, by argparse dest without the prefix.
# Each baseline flag defaults to None, so a non-None value means it was given.
CONFIGURATION_FLAGS = (
    "model",
    "max_seq_length",
    "item_prefix",
    "text",
    "scoring",
    "chunk_tokens",
    "entity_blend_weight",
)
# best-chunk scores against a query, so it has no vector to cluster.
CLUSTER_SCORING_MODES = tuple(mode for mode in eval_relevance.SCORING_MODES if mode != "best-chunk")


def _blend_weight(text: str) -> float:
    value = float(text)
    if not 0.0 <= value <= 1.0:
        raise argparse.ArgumentTypeError(f"blend weight must lie in 0 to 1, got {text}")
    return value


def _add_configuration_flags(parser: argparse.ArgumentParser, prefix: str = "") -> None:
    """The flags that describe one configuration, each named with `prefix`."""
    who = "the baseline's " if prefix else ""

    def default(name: str) -> str | None:
        return None if prefix else _FLAG_DEFAULTS[name]

    group = parser.add_argument_group("baseline configuration" if prefix else "configuration")
    group.add_argument(
        f"--{prefix}model", help=f"{who}sentence-transformers model (default: EMBEDDING_MODEL)"
    )
    group.add_argument(
        f"--{prefix}max-seq-length",
        type=int,
        help=f"tokens {who or 'the '}model reads (default: the model's own)",
    )
    group.add_argument(
        f"--{prefix}item-prefix",
        default=default("item_prefix"),
        help='prefix put on every item, both sides of each pair; for e5 compare "query: "'
        ' with "passage: "',
    )
    group.add_argument(
        f"--{prefix}text", choices=eval_relevance.TEXT_SOURCES, default=default("text")
    )
    group.add_argument(
        f"--{prefix}scoring", choices=CLUSTER_SCORING_MODES, default=default("scoring")
    )
    group.add_argument(
        f"--{prefix}chunk-tokens",
        type=int,
        help="tokens per chunk (default: max tokens"
        f" - {eval_relevance.CHUNK_HEADROOM_TOKENS}); stride is half",
    )
    # None for the candidate too: it resolves to the live setting when the
    # analyst's settings are read, not when the parser is built.
    group.add_argument(
        f"--{prefix}entity-blend-weight",
        type=_blend_weight,
        help=f"weight of entity MinHash similarity in {who or 'the '}clustering blend;"
        " 0 is cosine only (default: ENTITY_BLEND_WEIGHT, the analyst's live setting)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(__doc__ or "").split("\n\n")[0],
        epilog=(
            "Any --baseline-* flag clusters with a second configuration and compares the two"
            " by a paired bootstrap over stories. A baseline flag left out takes its default,"
            " not the candidate's value."
        ),
    )
    parser.add_argument("golden", type=Path, help="path to NAME.jsonl with story_id labels")
    _add_configuration_flags(parser)
    _add_configuration_flags(parser, eval_relevance.BASELINE_PREFIX)
    parser.add_argument(
        "--items",
        choices=ITEM_SCOPES,
        default="relevant",
        help="cluster the relevant items (as after the relevance gate) or all of them",
    )
    parser.add_argument(
        "--resamples",
        type=int,
        default=DEFAULT_RESAMPLES,
        help=f"bootstrap draws of the stories (default: {DEFAULT_RESAMPLES})",
    )
    parser.add_argument(
        "--seed", type=int, default=eval_bootstrap.DEFAULT_SEED, help="bootstrap RNG seed"
    )
    return parser


@dataclass(frozen=True)
class ClusterSpec:
    """A configuration as the command line names it, before its model is loaded."""

    embedding: eval_relevance.ConfigurationSpec
    entity_blend_weight: float


def _spec(args: argparse.Namespace, prefix: str) -> ClusterSpec:
    from anveshak.analyst.settings import settings

    def value(name: str) -> Any:
        return getattr(args, prefix.replace("-", "_") + name)

    def flag(name: str) -> str:
        given = value(name)
        return _FLAG_DEFAULTS[name] if given is None else given

    weight = value("entity_blend_weight")
    return ClusterSpec(
        embedding=eval_relevance.ConfigurationSpec(
            model=value("model"),
            # Clustering embeds items only; no query is built.
            query_builder="joined",
            options=eval_relevance.ScoringOptions(
                text=flag("text"), scoring=flag("scoring"), passage_prefix=flag("item_prefix")
            ),
            max_seq_length=value("max_seq_length"),
            chunk_tokens=value("chunk_tokens"),
        ),
        entity_blend_weight=settings.entity_blend_weight if weight is None else weight,
    )


def specs_from_args(args: argparse.Namespace) -> tuple[ClusterSpec, ClusterSpec | None]:
    """The candidate configuration, and the baseline if any baseline flag was given."""
    given = eval_relevance.baseline_given(args, CONFIGURATION_FLAGS)
    return _spec(args, ""), _spec(args, eval_relevance.BASELINE_PREFIX) if given else None


def load_configuration(
    spec: ClusterSpec, *, cache: eval_relevance.EmbedderCache
) -> ClusterConfiguration:
    return ClusterConfiguration(
        embedding=eval_relevance.load_configuration(spec.embedding, cache=cache),
        entity_blend_weight=spec.entity_blend_weight,
    )


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    candidate_spec, baseline_spec = specs_from_args(args)
    cache: eval_relevance.EmbedderCache = {}
    candidate = load_configuration(candidate_spec, cache=cache)
    baseline = load_configuration(baseline_spec, cache=cache) if baseline_spec else None
    print(
        run(
            args.golden,
            candidate,
            baseline=baseline,
            items=args.items,
            resamples=args.resamples,
            seed=args.seed,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
