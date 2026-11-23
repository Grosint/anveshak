#!/usr/bin/env python3
"""Measure how well an embedding separates and clusters stories.

Reads a golden set whose items carry a "story_id" (items reporting the same
real-world story share one; a one-off has none), embeds the relevant items
(or, with --items all, every item) the way the analyst would store them, and
reports:

- pair separation: ROC AUC of same-story against different-story cosine, over
  all pairs and over cross-language pairs only;
- clustering: the analyst's own find_narrative_clusters over a sweep of
  similarity thresholds, scored against story_id by pairwise precision,
  recall and F1, and by adjusted Rand index.

Entity MinHash blending is left out: it does not depend on the embedding
model, so it cannot change which model wins.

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
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from math import comb
from pathlib import Path

import numpy as np

# `python -I` leaves the script's directory off sys.path; the sibling module
# lives there and nowhere else.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import eval_relevance  # noqa: E402

ITEM_SCOPES = ("relevant", "all")
# Leiden starts from a random partition, so one run can flip a borderline
# community. Each threshold is run once per seed and the results averaged.
DEFAULT_SEEDS = (0, 1, 2, 3, 4)
# 0.40 to 0.975: MiniLM cosines peak near 0.7, e5 cosines sit in a high band near 0.9.
DEFAULT_THRESHOLDS = tuple(round(0.40 + 0.025 * i, 3) for i in range(24))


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
def _clustering_threshold(value: float) -> Iterator[None]:
    from anveshak.analyst.settings import settings

    before = settings.clustering_similarity_threshold
    settings.clustering_similarity_threshold = value
    try:
        yield
    finally:
        settings.clustering_similarity_threshold = before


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


def sweep(
    vectors: np.ndarray,
    story_ids: Sequence[str | None],
    *,
    source_ids: Sequence[str],
    thresholds: Sequence[float] = DEFAULT_THRESHOLDS,
    seeds: Sequence[int] = DEFAULT_SEEDS,
) -> list[SweepRow]:
    """Run the analyst's find_narrative_clusters at each similarity threshold."""
    from anveshak.analyst.clustering import EmbeddingRow, find_narrative_clusters

    rows = [
        EmbeddingRow(
            content_item_id=str(index), vector=vector, source_id=source, entity_minhash=None
        )
        for index, (vector, source) in enumerate(zip(vectors, source_ids, strict=True))
    ]
    results = []
    for threshold in thresholds:
        clusters, clustered, runs = [], [], []
        for seed in seeds:
            with _clustering_threshold(threshold), _leiden_seed(seed):
                groups, _edges = find_narrative_clusters(rows)
            clusters.append(len(groups))
            clustered.append(sum(len(members) for members in groups.values()))
            runs.append(partition_agreement(groups, story_ids))
        results.append(
            SweepRow(
                threshold=threshold,
                clusters=float(np.mean(clusters)),
                clustered_items=float(np.mean(clustered)),
                agreement=_mean_agreement(runs),
                seeds=len(seeds),
                f1_min=min(run.f1 for run in runs),
            )
        )
    return results


_fmt = eval_relevance.fmt_score


def render(
    *,
    model: str,
    config: str,
    items: int,
    scope: str,
    stories: int,
    auc_all: float | None,
    auc_cross: float | None,
    rows: Sequence[SweepRow],
) -> str:
    lines = [
        f"model: {model}",
        config,
        f"items: {items} ({scope}), stories with 2+ items: {stories}",
        f"same-story pair AUC, all pairs: {_fmt(auc_all)}",
        f"same-story pair AUC, cross-language pairs: {_fmt(auc_cross)}",
        "",
        f"clustering averaged over {rows[0].seeds} Leiden seeds" if rows else "",
        "threshold  clusters  clustered  precision  recall     F1  F1 min    ARI",
    ]
    for row in rows:
        a = row.agreement
        lines.append(
            f"{row.threshold:9.3f}  {row.clusters:8.1f}  {row.clustered_items:9.1f}"
            f"  {_fmt(a.precision):>9}  {a.recall:6.3f}  {a.f1:5.3f}  {row.f1_min:6.3f}"
            f"  {a.adjusted_rand:+.3f}"
        )
    best = max(rows, key=lambda row: (row.agreement.f1, row.threshold))
    lines += [
        "",
        f"best F1 {best.agreement.f1:.3f} at threshold {best.threshold:.3f}"
        f" (ARI {best.agreement.adjusted_rand:+.3f})",
    ]
    return "\n".join(lines)


def run(
    golden: Path,
    *,
    model: str,
    encode: eval_relevance.Encoder,
    options: eval_relevance.ScoringOptions,
    chunker: eval_relevance.Chunker | None,
    max_seq_length: int | None,
    thresholds: Sequence[float] = DEFAULT_THRESHOLDS,
    items: str = "relevant",
) -> str:
    """Cluster the relevant items, as the analyst does after its relevance gate,
    or all items, which brings in the off-topic stories as well."""
    if items not in ITEM_SCOPES:
        raise ValueError(f"items must be one of {ITEM_SCOPES}, got {items!r}")
    scope = items
    _topic, all_items = eval_relevance.load_golden(golden)
    chosen = [item for item in all_items if item.relevant or scope == "all"]
    if any(item.source_id is None for item in chosen):
        raise ValueError("every clustered item needs a source_id")
    vectors = eval_relevance.item_vectors(chosen, encode, options=options, chunker=chunker)
    story_ids = [item.story_id for item in chosen]
    languages = [item.language for item in chosen]
    similarity = vectors @ vectors.T
    stories = sum(1 for count in Counter(s for s in story_ids if s).values() if count >= 2)
    return render(
        model=model,
        config=eval_relevance.describe(options, max_seq_length),
        items=len(chosen),
        scope=scope,
        stories=stories,
        auc_all=pair_auc(similarity, story_ids),
        auc_cross=pair_auc(similarity, story_ids, languages=languages, cross_language=True),
        rows=sweep(
            vectors,
            story_ids,
            source_ids=[str(item.source_id) for item in chosen],
            thresholds=thresholds,
        ),
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("golden", type=Path, help="path to NAME.jsonl with story_id labels")
    parser.add_argument("--model", help="sentence-transformers model (default: EMBEDDING_MODEL)")
    parser.add_argument("--max-seq-length", type=int)
    parser.add_argument(
        "--item-prefix",
        default="",
        help="prefix put on every item, both sides of each pair; for e5 compare"
        ' "query: " with "passage: "',
    )
    parser.add_argument("--text", choices=eval_relevance.TEXT_SOURCES, default="original")
    parser.add_argument(
        "--scoring",
        # best-chunk scores against a query, so it has no vector to cluster.
        choices=[mode for mode in eval_relevance.SCORING_MODES if mode != "best-chunk"],
        default="whole",
    )
    parser.add_argument("--chunk-tokens", type=int)
    parser.add_argument(
        "--items",
        choices=ITEM_SCOPES,
        default="relevant",
        help="cluster the relevant items (as after the relevance gate) or all of them",
    )
    args = parser.parse_args(argv)
    args.model = args.model or eval_relevance.default_model()
    encode, chunker, max_seq_length = eval_relevance.load_embedder(
        args.model, max_seq_length=args.max_seq_length, chunk_tokens=args.chunk_tokens
    )
    options = eval_relevance.ScoringOptions(
        text=args.text, scoring=args.scoring, passage_prefix=args.item_prefix
    )
    print(
        run(
            args.golden,
            model=args.model,
            encode=encode,
            options=options,
            chunker=chunker,
            max_seq_length=max_seq_length,
            items=args.items,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
