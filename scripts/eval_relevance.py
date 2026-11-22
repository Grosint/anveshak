#!/usr/bin/env python3
"""Measure how well topic relevance scoring separates on-topic items.

Scores a hand-labelled golden set with a given embedding model and topic query
builder, then prints, for a range of cutoffs, how many items pass and the
precision and recall of the pass set. It also prints the cutoff the
calibration rule in anveshak.analyst.relevance picks for the same scores, and
numbers that do not depend on any cutoff: average precision, the gap between
the lowest-scored relevant item and the highest-scored irrelevant one, and the
score distribution of each label. The best-F1 cutoff is printed with them.

The flags select what is compared: the model, how many tokens it reads, the
e5 "query: " / "passage: " prefixes, whether an item is embedded from its
original text or its translation, and whether a long item is scored whole
(truncated by the model), by its best token window, or by the mean of its
window vectors.

Use it before changing how relevance is scored, and keep the change only if it
measurably widens the separation. Baselines and gate results go in hardware.md.

Runs inside the analyst container, which has the encoder and its model cache:

    docker compose -f infra/compose.yml cp scripts/eval_relevance.py \\
        analyse-worker:/tmp/eval_relevance.py
    docker compose -f infra/compose.yml cp tests/fixtures/relevance \\
        analyse-worker:/tmp/relevance
    docker compose -f infra/compose.yml exec analyse-worker \\
        python -I /tmp/eval_relevance.py /tmp/relevance/india_pakistan_border.jsonl \\
        --model intfloat/multilingual-e5-small --max-seq-length 512 \\
        --query-prefix "query: " --passage-prefix "passage: " --scoring best-chunk

A golden set is two files: NAME.jsonl, one item per line with at least
"title", "text" and "relevant", and NAME.topic.json with the topic's "name"
and "keywords". Optional item fields: "language", "translated_text",
"source_id", and "story_id" (read by eval_clustering.py).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import numpy as np

Encoder = Callable[[list[str]], np.ndarray]
# Splits one text into the passages a chunked scoring mode encodes.
Chunker = Callable[[str], list[str]]

TEXT_SOURCES = ("original", "translation")
SCORING_MODES = ("whole", "best-chunk", "mean-chunk")

# Cutoffs the table reports, from 0.15 to 0.50 in steps of 0.025.
DEFAULT_CUTOFFS = tuple(round(0.15 + 0.025 * i, 3) for i in range(15))


@dataclass(frozen=True)
class GoldenItem:
    title: str
    text: str
    relevant: bool
    language: str | None = None
    translated_text: str | None = None
    # Items reporting the same real-world story share a story_id; a one-off is None.
    story_id: str | None = None
    source_id: str | None = None


@dataclass(frozen=True)
class ScoringOptions:
    """How an item becomes the vector it is scored with.

    text: "original" embeds the item as collected; "translation" embeds the
    NLLB translation where the item has one, which is what the analyst does
    today. scoring: "whole" encodes the text once, so the model truncates it;
    "best-chunk" scores every token window and keeps the highest; "mean-chunk"
    scores the normalised mean of the window vectors, the candidate for the one
    vector the analyst stores.
    """

    text: str = "original"
    scoring: str = "whole"
    query_prefix: str = ""
    passage_prefix: str = ""

    def __post_init__(self) -> None:
        if self.text not in TEXT_SOURCES:
            raise ValueError(f"text must be one of {TEXT_SOURCES}, got {self.text!r}")
        if self.scoring not in SCORING_MODES:
            raise ValueError(f"scoring must be one of {SCORING_MODES}, got {self.scoring!r}")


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
class BestF1:
    cutoff: float
    precision: float
    recall: float
    f1: float


@dataclass(frozen=True)
class Distribution:
    p10: float
    p50: float
    p90: float

    @classmethod
    def of(cls, values: np.ndarray) -> Distribution:
        p10, p50, p90 = np.percentile(values, [10, 50, 90])
        return cls(p10=float(p10), p50=float(p50), p90=float(p90))


@dataclass(frozen=True)
class Evaluation:
    rows: tuple[CutoffRow, ...]
    average_precision: float
    gap: float
    relevant: int
    total: int
    best_f1: BestF1
    relevant_scores: Distribution
    irrelevant_scores: Distribution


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
        items.append(
            GoldenItem(
                title=row["title"],
                text=row["text"],
                relevant=row["relevant"],
                language=row.get("language"),
                translated_text=row.get("translated_text"),
                story_id=row.get("story_id"),
                source_id=row.get("source_id"),
            )
        )
    return topic, items


def token_windows(token_count: int, *, size: int, stride: int) -> list[tuple[int, int]]:
    """Half-open [start, end) token windows of `size`, starting every `stride` tokens.

    The last window ends on the final token, so no token is left out; it may
    overlap its neighbour by more than the others do.
    """
    if token_count <= 0:
        return []
    if token_count <= size:
        return [(0, token_count)]
    windows = [(start, start + size) for start in range(0, token_count - size + 1, stride)]
    if windows[-1][1] < token_count:
        windows.append((token_count - size, token_count))
    return windows


def item_text(item: GoldenItem, source: str) -> str:
    """The text an item is embedded from: its translation when asked and present."""
    if source == "translation" and item.translated_text:
        return item.translated_text
    return item.text


def _normalise(rows: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(rows, axis=-1, keepdims=True)
    return rows / np.where(norms == 0, 1.0, norms)


def _chunk_vectors(
    items: Sequence[GoldenItem],
    encode: Encoder,
    options: ScoringOptions,
    chunker: Chunker | None,
) -> list[np.ndarray]:
    """One (chunks x dim) array per item, encoded in a single batch."""
    if chunker is None:
        raise ValueError(f"scoring {options.scoring!r} needs a chunker")
    chunked = [chunker(item_text(item, options.text)) or [""] for item in items]
    flat = [options.passage_prefix + chunk for chunks in chunked for chunk in chunks]
    vectors = encode(flat)
    out, start = [], 0
    for chunks in chunked:
        out.append(vectors[start : start + len(chunks)])
        start += len(chunks)
    return out


def item_vectors(
    items: Sequence[GoldenItem],
    encode: Encoder,
    *,
    options: ScoringOptions,
    chunker: Chunker | None = None,
) -> np.ndarray:
    """The single L2-normalised vector per item that the analyst would store.

    "whole" encodes the text once; "mean-chunk" averages the window vectors.
    "best-chunk" has no single vector, so it is refused here.
    """
    if options.scoring == "best-chunk":
        raise ValueError("best-chunk scores against a query and has no single item vector")
    if options.scoring == "whole":
        return np.asarray(
            encode([options.passage_prefix + item_text(item, options.text) for item in items])
        )
    per_item = _chunk_vectors(items, encode, options, chunker)
    return _normalise(np.vstack([chunks.mean(axis=0) for chunks in per_item]))


def score_items(
    items: Sequence[GoldenItem],
    query_text: str,
    encode: Encoder,
    *,
    options: ScoringOptions | None = None,
    chunker: Chunker | None = None,
) -> list[float]:
    """Cosine similarity of each item to the query, as the analyst scores it.

    The encoder must return L2-normalised rows, so the dot product is the cosine.
    """
    options = options or ScoringOptions()
    if options.scoring != "whole" and chunker is None:
        raise ValueError(f"scoring {options.scoring!r} needs a chunker")
    query = encode([options.query_prefix + query_text])[0]
    if options.scoring == "best-chunk":
        per_item = _chunk_vectors(items, encode, options, chunker)
        return [float((chunks @ query).max()) for chunks in per_item]
    vectors = item_vectors(items, encode, options=options, chunker=chunker)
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
        best_f1=_best_f1(values, truth),
        relevant_scores=Distribution.of(values[truth]),
        irrelevant_scores=Distribution.of(values[~truth]),
    )


def _best_f1(values: np.ndarray, truth: np.ndarray) -> BestF1:
    """The cutoff, among the observed scores, that maximises F1 of the pass set.

    Ties go to the higher cutoff, which passes fewer items.
    """
    best: BestF1 | None = None
    relevant = int(truth.sum())
    for cutoff in sorted(set(values.tolist()), reverse=True):
        passed = values >= cutoff
        hits = int((passed & truth).sum())
        if hits == 0:
            continue
        precision = hits / int(passed.sum())
        recall = hits / relevant
        f1 = 2 * precision * recall / (precision + recall)
        if best is None or f1 > best.f1:
            best = BestF1(cutoff=float(cutoff), precision=precision, recall=recall, f1=f1)
    if best is None:  # unreachable: evaluate() refuses a set with no relevant item
        raise ValueError("no cutoff passes a relevant item")
    return best


def fmt_score(value: float | None) -> str:
    return "  -  " if value is None else f"{value:.3f}"


def _fmt_distribution(label: str, dist: Distribution) -> str:
    return f"{label} p10 {dist.p10:.3f}  p50 {dist.p50:.3f}  p90 {dist.p90:.3f}"


def render(
    evaluation: Evaluation,
    *,
    model: str,
    query: str,
    calibrated_cutoff: float | None,
    config: str | None = None,
) -> str:
    best = evaluation.best_f1
    lines = [
        f"model: {model}",
        *([config] if config else []),
        f"query: {query}",
        f"items: {evaluation.total}, relevant: {evaluation.relevant}",
        f"average precision: {evaluation.average_precision:.3f}",
        f"gap (lowest relevant - highest irrelevant): {evaluation.gap:+.3f}",
        f"best F1 {best.f1:.3f} at cutoff {best.cutoff:.3f}"
        f" (precision {best.precision:.3f}, recall {best.recall:.3f})",
        _fmt_distribution("relevant  ", evaluation.relevant_scores),
        _fmt_distribution("irrelevant", evaluation.irrelevant_scores),
        "",
        "cutoff  passing  hits  precision  recall",
    ]
    for row in evaluation.rows:
        lines.append(
            f"{row.cutoff:6.3f}  {row.passing:7d}  {row.true_positives:4d}"
            f"  {fmt_score(row.precision):>9}  {row.recall:6.3f}"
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


class _Tokenizer(Protocol):
    def __call__(
        self, text: str, *, add_special_tokens: bool, return_offsets_mapping: bool
    ) -> Mapping[str, Sequence[tuple[int, int]]]: ...


# Room left in a model window for the prefix and the special tokens around a chunk.
CHUNK_HEADROOM_TOKENS = 16


def tokenizer_chunker(tokenizer: _Tokenizer, *, chunk_tokens: int, stride: int) -> Chunker:
    """Split text into overlapping windows of the model's own tokens.

    Each chunk is a slice of the original text, from its first token's start
    to its last token's end, so the model re-tokenises exactly that span.
    """

    def chunk(text: str) -> list[str]:
        offsets = tokenizer(text, add_special_tokens=False, return_offsets_mapping=True)[
            "offset_mapping"
        ]
        windows = token_windows(len(offsets), size=chunk_tokens, stride=stride)
        if not windows:
            return [""]
        return [text[offsets[begin][0] : offsets[end - 1][1]] for begin, end in windows]

    return chunk


def sentence_transformer_encoder(
    model: str, *, max_seq_length: int | None = None
) -> tuple[Encoder, _Tokenizer, int]:
    """An encoder for `model`, its tokenizer, and the sequence length it truncates at."""
    from sentence_transformers import SentenceTransformer

    encoder = SentenceTransformer(model)
    if max_seq_length is not None:
        encoder.max_seq_length = max_seq_length

    def encode(texts: list[str]) -> np.ndarray:
        return np.asarray(encoder.encode(texts, normalize_embeddings=True))

    return encode, encoder.tokenizer, int(encoder.max_seq_length)


def load_embedder(
    model: str, *, max_seq_length: int | None, chunk_tokens: int | None
) -> tuple[Encoder, Chunker, int]:
    """Encoder, chunker over the model's own tokens, and the sequence length in force.

    Chunks default to the sequence length less CHUNK_HEADROOM_TOKENS, with a
    stride of half a chunk.
    """
    encode, tokenizer, seq_length = sentence_transformer_encoder(
        model, max_seq_length=max_seq_length
    )
    size = chunk_tokens or seq_length - CHUNK_HEADROOM_TOKENS
    return encode, tokenizer_chunker(tokenizer, chunk_tokens=size, stride=size // 2), seq_length


def default_model() -> str:
    from anveshak.analyst.settings import settings

    return settings.embedding_model


def describe(options: ScoringOptions, max_seq_length: int | None) -> str:
    tokens = "model default" if max_seq_length is None else str(max_seq_length)
    return (
        f"max tokens: {tokens}, text: {options.text}, scoring: {options.scoring}\n"
        f"prefixes: query {options.query_prefix!r}, passage {options.passage_prefix!r}"
    )


def run(
    golden: Path,
    *,
    model: str,
    query_builder: str,
    encode: Encoder,
    options: ScoringOptions | None = None,
    chunker: Chunker | None = None,
    max_seq_length: int | None = None,
) -> str:
    options = options or ScoringOptions()
    topic, items = load_golden(golden)
    query = QUERY_BUILDERS[query_builder](topic)
    scores = score_items(items, query, encode, options=options, chunker=chunker)
    evaluation = evaluate(scores, [item.relevant for item in items])
    return render(
        evaluation,
        model=model,
        query=query,
        calibrated_cutoff=calibrated_cutoff(scores),
        config=describe(options, max_seq_length),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("golden", type=Path, help="path to NAME.jsonl")
    parser.add_argument("--model", help="sentence-transformers model (default: EMBEDDING_MODEL)")
    parser.add_argument("--query", choices=sorted(QUERY_BUILDERS), default="joined")
    parser.add_argument(
        "--max-seq-length", type=int, help="tokens the model reads (default: the model's own)"
    )
    parser.add_argument("--query-prefix", default="", help='e5 models expect "query: "')
    parser.add_argument("--passage-prefix", default="", help='e5 models expect "passage: "')
    parser.add_argument("--text", choices=TEXT_SOURCES, default="original")
    parser.add_argument("--scoring", choices=SCORING_MODES, default="whole")
    parser.add_argument(
        "--chunk-tokens",
        type=int,
        help=f"tokens per chunk (default: max tokens - {CHUNK_HEADROOM_TOKENS}); stride is half",
    )
    return parser


def options_from_args(args: argparse.Namespace) -> ScoringOptions:
    return ScoringOptions(
        text=args.text,
        scoring=args.scoring,
        query_prefix=args.query_prefix,
        passage_prefix=args.passage_prefix,
    )


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    args.model = args.model or default_model()
    encode, chunker, max_seq_length = load_embedder(
        args.model, max_seq_length=args.max_seq_length, chunk_tokens=args.chunk_tokens
    )

    print(
        run(
            args.golden,
            model=args.model,
            query_builder=args.query,
            encode=encode,
            options=options_from_args(args),
            chunker=chunker,
            max_seq_length=max_seq_length,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
