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

Average precision carries a 95% bootstrap confidence interval over the items,
seeded so a rerun gives the same interval (--resamples, --seed). Any
--baseline-* flag scores a second configuration and prints its AP and the
paired interval of the difference: both configurations are scored on the same
resampled items. A baseline flag left out takes its default, not the
candidate's value.

Use it before changing how relevance is scored. Baselines, the go/no-go rule
and gate results go in hardware.md.

Runs inside the analyst container, which has the encoder and its model cache.
eval_bootstrap.py must sit next to it:

    docker compose -f infra/compose.yml cp scripts/eval_relevance.py \\
        analyse-worker:/tmp/eval_relevance.py
    docker compose -f infra/compose.yml cp scripts/eval_bootstrap.py \\
        analyse-worker:/tmp/eval_bootstrap.py
    docker compose -f infra/compose.yml cp tests/fixtures/relevance \\
        analyse-worker:/tmp/relevance
    docker compose -f infra/compose.yml exec analyse-worker \\
        python -I /tmp/eval_relevance.py /tmp/relevance/india_pakistan_border.jsonl \\
        --model intfloat/multilingual-e5-small --max-seq-length 512 \\
        --query-prefix "query: " --passage-prefix "passage: " --scoring best-chunk \\
        --baseline-model intfloat/multilingual-e5-small --baseline-max-seq-length 512 \\
        --baseline-query-prefix "query: " --baseline-passage-prefix "passage: "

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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import numpy as np

# `python -I` leaves the script's directory off sys.path; the sibling module
# lives there and nowhere else.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import eval_bootstrap  # noqa: E402

Encoder = Callable[[list[str]], np.ndarray]
# Splits one text into the passages a chunked scoring mode encodes.
Chunker = Callable[[str], list[str]]

TEXT_SOURCES = ("original", "translation")
SCORING_MODES = ("whole", "best-chunk", "mean-chunk")

# Cutoffs the table reports, from 0.15 to 0.50 in steps of 0.025.
DEFAULT_CUTOFFS = tuple(round(0.15 + 0.025 * i, 3) for i in range(15))

# AP on ~100 items costs well under a millisecond, so many draws are cheap and
# keep the interval's tails stable from one seed to the next.
DEFAULT_RESAMPLES = 10_000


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
class Comparison:
    """The baseline configuration's AP, and the candidate's AP minus it.

    Both come from the same resampled items as the candidate's own interval.
    """

    baseline: eval_bootstrap.Estimate
    difference: eval_bootstrap.Estimate


@dataclass(frozen=True)
class BootstrapRun:
    """How the intervals were drawn: items resampled with replacement."""

    resamples: int
    seed: int
    # Draws scored, and draws dropped because they held no relevant item.
    kept: int
    skipped: int


@dataclass(frozen=True)
class Evaluation:
    rows: tuple[CutoffRow, ...]
    average_precision: eval_bootstrap.Estimate
    comparison: Comparison | None
    bootstrap: BootstrapRun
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


def average_precision(values: np.ndarray, truth: np.ndarray) -> float | None:
    """Mean of precision at the rank of each relevant item; None with no relevant item."""
    ranked = truth[np.argsort(-values, kind="stable")]
    if not ranked.any():
        return None
    hits_so_far = np.cumsum(ranked)
    ranks = np.arange(1, ranked.size + 1)
    return float((hits_so_far / ranks)[ranked].mean())


def _ap_statistic(values: np.ndarray, truth: np.ndarray) -> eval_bootstrap.Statistic:
    return lambda indices: average_precision(values[indices], truth[indices])


def evaluate(
    scores: Sequence[float],
    labels: Sequence[bool],
    cutoffs: Sequence[float] = DEFAULT_CUTOFFS,
    *,
    baseline_scores: Sequence[float] | None = None,
    resamples: int = DEFAULT_RESAMPLES,
    seed: int = eval_bootstrap.DEFAULT_SEED,
) -> Evaluation:
    """Cutoff table and cutoff-free numbers, with a 95% bootstrap interval on AP.

    With baseline_scores, the baseline configuration's scores for the same
    items, the AP difference (these scores minus the baseline) gets a paired
    interval: both are scored on the same resampled items.
    """
    values = np.asarray(scores, dtype=np.float64)
    truth = np.asarray(labels, dtype=bool)
    relevant = int(truth.sum())
    if relevant == 0 or relevant == truth.size:
        raise ValueError("golden set needs both relevant and irrelevant items")
    if baseline_scores is not None and len(baseline_scores) != truth.size:
        raise ValueError(
            f"baseline scores {len(baseline_scores)} items, the candidate {truth.size}"
        )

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

    units = eval_bootstrap.item_units(truth.size)
    comparison: Comparison | None = None
    if baseline_scores is None:
        single = eval_bootstrap.bootstrap(
            units, _ap_statistic(values, truth), resamples=resamples, seed=seed
        )
        estimate, kept, skipped = single.estimate, single.kept, single.skipped
    else:
        paired = eval_bootstrap.paired_bootstrap(
            units,
            _ap_statistic(values, truth),
            _ap_statistic(np.asarray(baseline_scores, dtype=np.float64), truth),
            resamples=resamples,
            seed=seed,
        )
        estimate, kept, skipped = paired.candidate, paired.kept, paired.skipped
        comparison = Comparison(baseline=paired.baseline, difference=paired.difference)

    gap = float(values[truth].min() - values[~truth].max())
    return Evaluation(
        rows=tuple(rows),
        average_precision=estimate,
        comparison=comparison,
        bootstrap=BootstrapRun(resamples=resamples, seed=seed, kept=kept, skipped=skipped),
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


def configuration_header(*, model: str, query: str, config: str | None = None) -> list[str]:
    """The lines that say which configuration a result belongs to."""
    return [f"model: {model}", *(config.splitlines() if config else []), f"query: {query}"]


def _bootstrap_line(evaluation: Evaluation) -> str:
    run = evaluation.bootstrap
    paired = " paired" if evaluation.comparison is not None else ""
    line = f"bootstrap: {run.resamples}{paired} resamples of items, seed {run.seed}"
    if run.skipped:
        line += f", {run.skipped} dropped for holding no relevant item"
    return line


def _comparison_lines(comparison: Comparison) -> list[str]:
    difference = comparison.difference
    verdict = "excludes" if difference.interval.excludes_zero() else "includes"
    return [
        f"baseline average precision: {comparison.baseline.format()}",
        f"AP difference (candidate - baseline): {difference.format(signed=True)},"
        f" interval {verdict} zero",
    ]


def render(
    evaluation: Evaluation,
    *,
    header: Sequence[str],
    calibrated_cutoff: float | None,
    baseline: Sequence[str] = (),
) -> str:
    """The report for the configuration `header` names; `baseline` is the baseline's header.

    The cutoff table and distributions are the candidate's; the baseline
    contributes its AP and the difference.
    """
    best = evaluation.best_f1
    comparison = evaluation.comparison
    lines = [
        *header,
        *(f"baseline {line}" for line in baseline),
        f"items: {evaluation.total}, relevant: {evaluation.relevant}",
        f"average precision: {evaluation.average_precision.format()}",
        *(_comparison_lines(comparison) if comparison is not None else []),
        _bootstrap_line(evaluation),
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


@dataclass(frozen=True)
class Configuration:
    """One way of scoring the golden set: a loaded model and how it is used."""

    model: str
    encode: Encoder
    query_builder: str = "joined"
    options: ScoringOptions = field(default_factory=ScoringOptions)
    chunker: Chunker | None = None
    max_seq_length: int | None = None

    def query(self, topic: Topic) -> str:
        return QUERY_BUILDERS[self.query_builder](topic)

    def header(self, topic: Topic) -> list[str]:
        return configuration_header(
            model=self.model,
            query=self.query(topic),
            config=describe(self.options, self.max_seq_length),
        )

    def score(self, topic: Topic, items: Sequence[GoldenItem]) -> list[float]:
        return score_items(
            items, self.query(topic), self.encode, options=self.options, chunker=self.chunker
        )


def run(
    golden: Path,
    candidate: Configuration,
    *,
    baseline: Configuration | None = None,
    resamples: int = DEFAULT_RESAMPLES,
    seed: int = eval_bootstrap.DEFAULT_SEED,
) -> str:
    """Score the golden set with `candidate`, and compare it with `baseline` if given.

    The comparison is paired: both configurations are scored on the same
    resampled items.
    """
    topic, items = load_golden(golden)
    scores = candidate.score(topic, items)
    baseline_scores = baseline.score(topic, items) if baseline is not None else None
    evaluation = evaluate(
        scores,
        [item.relevant for item in items],
        baseline_scores=baseline_scores,
        resamples=resamples,
        seed=seed,
    )
    return render(
        evaluation,
        header=candidate.header(topic),
        calibrated_cutoff=calibrated_cutoff(scores),
        baseline=baseline.header(topic) if baseline is not None else (),
    )


@dataclass(frozen=True)
class ConfigurationSpec:
    """A configuration as the command line names it, before its model is loaded.

    model None means EMBEDDING_MODEL.
    """

    model: str | None
    query_builder: str
    options: ScoringOptions
    max_seq_length: int | None
    chunk_tokens: int | None


# Flag defaults, shared by the candidate's flags and the baseline's.
_FLAG_DEFAULTS = {
    "query": "joined",
    "query_prefix": "",
    "passage_prefix": "",
    "text": "original",
    "scoring": "whole",
}
BASELINE_PREFIX = "baseline-"
# Every flag _add_configuration_flags adds, by argparse dest without the prefix.
# Each baseline flag defaults to None, so a non-None value means it was given.
CONFIGURATION_FLAGS = (
    "model",
    "query",
    "max_seq_length",
    "query_prefix",
    "passage_prefix",
    "text",
    "scoring",
    "chunk_tokens",
)


def _add_configuration_flags(parser: argparse.ArgumentParser, prefix: str = "") -> None:
    """The flags that describe one configuration, each named with `prefix`.

    Baseline flags default to None, so main can tell whether any was given.
    """
    who = "the baseline's " if prefix else ""

    def default(name: str) -> str | None:
        return None if prefix else _FLAG_DEFAULTS[name]

    group = parser.add_argument_group("baseline configuration" if prefix else "configuration")
    group.add_argument(
        f"--{prefix}model", help=f"{who}sentence-transformers model (default: EMBEDDING_MODEL)"
    )
    group.add_argument(f"--{prefix}query", choices=sorted(QUERY_BUILDERS), default=default("query"))
    group.add_argument(
        f"--{prefix}max-seq-length",
        type=int,
        help=f"tokens {who or 'the '}model reads (default: the model's own)",
    )
    group.add_argument(
        f"--{prefix}query-prefix",
        default=default("query_prefix"),
        help='e5 models expect "query: "',
    )
    group.add_argument(
        f"--{prefix}passage-prefix",
        default=default("passage_prefix"),
        help='e5 models expect "passage: "',
    )
    group.add_argument(f"--{prefix}text", choices=TEXT_SOURCES, default=default("text"))
    group.add_argument(f"--{prefix}scoring", choices=SCORING_MODES, default=default("scoring"))
    group.add_argument(
        f"--{prefix}chunk-tokens",
        type=int,
        help=f"tokens per chunk (default: max tokens - {CHUNK_HEADROOM_TOKENS}); stride is half",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(__doc__ or "").split("\n\n")[0],
        epilog=(
            "Any --baseline-* flag scores a second configuration and compares the two by a"
            " paired bootstrap. A baseline flag left out takes its default, not the"
            " candidate's value."
        ),
    )
    parser.add_argument("golden", type=Path, help="path to NAME.jsonl")
    _add_configuration_flags(parser)
    _add_configuration_flags(parser, BASELINE_PREFIX)
    parser.add_argument(
        "--resamples",
        type=int,
        default=DEFAULT_RESAMPLES,
        help=f"bootstrap draws of the items (default: {DEFAULT_RESAMPLES})",
    )
    parser.add_argument(
        "--seed", type=int, default=eval_bootstrap.DEFAULT_SEED, help="bootstrap RNG seed"
    )
    return parser


def _spec(args: argparse.Namespace, prefix: str) -> ConfigurationSpec:
    def value(name: str) -> Any:
        return getattr(args, prefix.replace("-", "_") + name)

    def flag(name: str) -> str:
        given = value(name)
        return _FLAG_DEFAULTS[name] if given is None else given

    return ConfigurationSpec(
        model=value("model"),
        query_builder=flag("query"),
        options=ScoringOptions(
            text=flag("text"),
            scoring=flag("scoring"),
            query_prefix=flag("query_prefix"),
            passage_prefix=flag("passage_prefix"),
        ),
        max_seq_length=value("max_seq_length"),
        chunk_tokens=value("chunk_tokens"),
    )


def baseline_given(args: argparse.Namespace, flags: Sequence[str]) -> bool:
    """Whether any of the baseline's `flags` (argparse dests without the prefix) was given.

    Baseline flags default to None, so a non-None value means it was given.
    """
    attribute = BASELINE_PREFIX.replace("-", "_")
    return any(getattr(args, attribute + name) is not None for name in flags)


def specs_from_args(
    args: argparse.Namespace,
) -> tuple[ConfigurationSpec, ConfigurationSpec | None]:
    """The candidate configuration, and the baseline if any baseline flag was given."""
    given = baseline_given(args, CONFIGURATION_FLAGS)
    return _spec(args, ""), _spec(args, BASELINE_PREFIX) if given else None


# Loaded models by (model, max_seq_length, chunk_tokens), so two configurations
# that differ only in how they use a model load it once.
EmbedderCache = dict[tuple[str, int | None, int | None], tuple[Encoder, Chunker, int]]


def load_configuration(
    spec: ConfigurationSpec,
    *,
    cache: EmbedderCache,
) -> Configuration:
    """Load the model `spec` names, reusing one already loaded with the same settings."""
    model = spec.model or default_model()
    key = (model, spec.max_seq_length, spec.chunk_tokens)
    if key not in cache:
        cache[key] = load_embedder(
            model, max_seq_length=spec.max_seq_length, chunk_tokens=spec.chunk_tokens
        )
    encode, chunker, max_seq_length = cache[key]
    return Configuration(
        model=model,
        encode=encode,
        query_builder=spec.query_builder,
        options=spec.options,
        chunker=chunker,
        max_seq_length=max_seq_length,
    )


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    candidate_spec, baseline_spec = specs_from_args(args)
    cache: EmbedderCache = {}
    candidate = load_configuration(candidate_spec, cache=cache)
    baseline = load_configuration(baseline_spec, cache=cache) if baseline_spec else None

    print(run(args.golden, candidate, baseline=baseline, resamples=args.resamples, seed=args.seed))
    return 0


if __name__ == "__main__":
    sys.exit(main())
