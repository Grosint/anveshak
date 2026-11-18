#!/usr/bin/env python3
"""Measure how well topic relevance scoring separates on-topic items.

Scores a hand-labelled golden set with a given embedding model and topic query
builder, then prints, for a range of cutoffs, how many items pass and the
precision and recall of the pass set. It also prints the cutoff the
calibration rule in anveshak.analyst.relevance picks for the same scores, and
two numbers that do not depend on any cutoff: average precision, and the gap
between the lowest-scored relevant item and the highest-scored irrelevant one.

Use it before changing how relevance is scored, and keep the change only if it
measurably widens the separation. The baseline is recorded in hardware.md.

Runs inside the analyst container, which has the encoder and its model cache:

    docker compose -f infra/compose.yml cp scripts/eval_relevance.py \\
        analyse-worker:/tmp/eval_relevance.py
    docker compose -f infra/compose.yml cp tests/fixtures/relevance \\
        analyse-worker:/tmp/relevance
    docker compose -f infra/compose.yml exec analyse-worker \\
        python /tmp/eval_relevance.py /tmp/relevance/india_pakistan_border.jsonl

A golden set is two files: NAME.jsonl, one item per line with at least
"title", "text" and "relevant", and NAME.topic.json with the topic's "name"
and "keywords".
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np

Encoder = Callable[[list[str]], np.ndarray]

# Cutoffs the table reports, from 0.15 to 0.50 in steps of 0.025.
DEFAULT_CUTOFFS = tuple(round(0.15 + 0.025 * i, 3) for i in range(15))


@dataclass(frozen=True)
class GoldenItem:
    title: str
    text: str
    relevant: bool


@dataclass(frozen=True)
class Topic:
    name: str
    keywords: tuple[str, ...]


@dataclass(frozen=True)
class CutoffRow:
    cutoff: float
    passing: int
    true_positives: int
    precision: float | None
    recall: float


@dataclass(frozen=True)
class Evaluation:
    rows: tuple[CutoffRow, ...]
    average_precision: float
    gap: float
    relevant: int
    total: int


def _query_joined(topic: Topic) -> str:
    from anveshak.analyst.relevance import build_topic_query_text

    return build_topic_query_text(topic.name, list(topic.keywords))


def _query_name(topic: Topic) -> str:
    return topic.name


QUERY_BUILDERS: dict[str, Callable[[Topic], str]] = {
    "joined": _query_joined,
    "name": _query_name,
}


def load_golden(path: Path) -> tuple[Topic, list[GoldenItem]]:
    """Read NAME.jsonl and its NAME.topic.json sidecar."""
    meta = json.loads(path.with_suffix(".topic.json").read_text(encoding="utf-8"))
    topic = Topic(name=meta["name"], keywords=tuple(meta["keywords"]))
    items = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        items.append(GoldenItem(title=row["title"], text=row["text"], relevant=row["relevant"]))
    return topic, items


def score_items(items: Sequence[GoldenItem], query_text: str, encode: Encoder) -> list[float]:
    """Cosine similarity of each item's text to the query, as the analyst scores it.

    The encoder must return L2-normalised rows, so the dot product is the cosine.
    """
    vectors = encode([item.text for item in items])
    query = encode([query_text])[0]
    return [float(score) for score in vectors @ query]


def evaluate(
    scores: Sequence[float],
    labels: Sequence[bool],
    cutoffs: Sequence[float] = DEFAULT_CUTOFFS,
) -> Evaluation:
    values = np.asarray(scores, dtype=np.float64)
    truth = np.asarray(labels, dtype=bool)
    relevant = int(truth.sum())
    if relevant == 0 or relevant == truth.size:
        raise ValueError("golden set needs both relevant and irrelevant items")

    rows = []
    for cutoff in cutoffs:
        passed = values >= cutoff
        passing = int(passed.sum())
        hits = int((passed & truth).sum())
        rows.append(
            CutoffRow(
                cutoff=cutoff,
                passing=passing,
                true_positives=hits,
                precision=hits / passing if passing else None,
                recall=hits / relevant,
            )
        )

    # Average precision: mean of precision at the rank of each relevant item.
    ranked = truth[np.argsort(-values, kind="stable")]
    hits_so_far = np.cumsum(ranked)
    ranks = np.arange(1, ranked.size + 1)
    average_precision = float((hits_so_far / ranks)[ranked].mean())

    gap = float(values[truth].min() - values[~truth].max())
    return Evaluation(
        rows=tuple(rows),
        average_precision=average_precision,
        gap=gap,
        relevant=relevant,
        total=int(truth.size),
    )


def _fmt(value: float | None) -> str:
    return "  -  " if value is None else f"{value:.3f}"


def render(
    evaluation: Evaluation, *, model: str, query: str, calibrated_cutoff: float | None
) -> str:
    lines = [
        f"model: {model}",
        f"query: {query}",
        f"items: {evaluation.total}, relevant: {evaluation.relevant}",
        f"average precision: {evaluation.average_precision:.3f}",
        f"gap (lowest relevant - highest irrelevant): {evaluation.gap:+.3f}",
        "",
        "cutoff  passing  hits  precision  recall",
    ]
    for row in evaluation.rows:
        lines.append(
            f"{row.cutoff:6.3f}  {row.passing:7d}  {row.true_positives:4d}"
            f"  {_fmt(row.precision):>9}  {row.recall:6.3f}"
        )
    lines.append("")
    if calibrated_cutoff is None:
        lines.append("calibration rule: skipped for this set")
    else:
        lines.append(
            f"calibration rule picks {calibrated_cutoff:.3f}. The golden set over-samples"
            " high scores, so the live topic's cutoff can differ."
        )
    return "\n".join(lines)


def calibrated_cutoff(scores: Sequence[float]) -> float | None:
    from anveshak.analyst.relevance import CalibrationResult, calibrate_scores

    result = calibrate_scores(scores)
    return result.cutoff if isinstance(result, CalibrationResult) else None


def sentence_transformer_encoder(model: str) -> Encoder:
    from sentence_transformers import SentenceTransformer

    encoder = SentenceTransformer(model)

    def encode(texts: list[str]) -> np.ndarray:
        return np.asarray(encoder.encode(texts, normalize_embeddings=True))

    return encode


def run(golden: Path, *, model: str, query_builder: str, encode: Encoder) -> str:
    topic, items = load_golden(golden)
    query = QUERY_BUILDERS[query_builder](topic)
    scores = score_items(items, query, encode)
    evaluation = evaluate(scores, [item.relevant for item in items])
    return render(evaluation, model=model, query=query, calibrated_cutoff=calibrated_cutoff(scores))


def main(argv: Sequence[str] | None = None) -> int:
    from anveshak.analyst.settings import settings

    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("golden", type=Path, help="path to NAME.jsonl")
    parser.add_argument(
        "--model",
        default=settings.embedding_model,
        help="sentence-transformers model (default: EMBEDDING_MODEL)",
    )
    parser.add_argument("--query", choices=sorted(QUERY_BUILDERS), default="joined")
    args = parser.parse_args(argv)

    print(
        run(
            args.golden,
            model=args.model,
            query_builder=args.query,
            encode=sentence_transformer_encoder(args.model),
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
