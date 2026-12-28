"""The relevance eval harness runs over the golden set, so it cannot rot.

The encoder is mocked: these tests check the harness and the fixture, not a
model. The real runs happen inside the analyst container; their results go in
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
FULLTEXT = ROOT / "tests" / "fixtures" / "relevance" / "india_pakistan_border_fulltext.jsonl"


def _load_script():
    spec = importlib.util.spec_from_file_location("eval_relevance", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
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


class TestFullTextGoldenSet:
    """The set the embedding-model gate is measured on."""

    def test_has_enough_relevant_items_and_both_languages(self):
        topic, items = eval_relevance.load_golden(FULLTEXT)

        assert topic.name == "India Pakistan Border Tension"
        assert sum(item.relevant for item in items) >= 30
        assert {item.language for item in items} == {"en", "hi"}
        assert all(item.source_id for item in items)
        # Hindi items carry the NLLB translation, so both text sources can be scored.
        assert all(item.translated_text for item in items if item.language == "hi")

    def test_keeps_full_text_rather_than_a_1200_character_head(self):
        _topic, items = eval_relevance.load_golden(FULLTEXT)

        assert sum(len(item.text) > 2000 for item in items) >= len(items) // 3

    def test_has_cross_language_stories_among_the_relevant_items(self):
        _topic, items = eval_relevance.load_golden(FULLTEXT)
        languages: dict[str, set[str | None]] = {}
        for item in items:
            if item.relevant and item.story_id:
                languages.setdefault(item.story_id, set()).add(item.language)

        cross = {story for story, langs in languages.items() if len(langs) > 1}
        assert {"malik-visit", "lateef-bhat-killing"} <= cross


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
        assert evaluation.average_precision.value == pytest.approx(5 / 6)
        assert evaluation.gap == pytest.approx(0.4 - 0.45)

    def test_refuses_a_set_with_one_label(self):
        with pytest.raises(ValueError):
            eval_relevance.evaluate([0.1, 0.2], [True, True])


def _perfect_and_random(count: int = 60, relevant: int = 20, seed: int = 0):
    """Labels, a scorer that ranks every relevant item first, and a random scorer."""
    rng = np.random.default_rng(seed)
    labels = [index < relevant for index in range(count)]
    perfect = [1.0 + rng.random() if label else rng.random() for label in labels]
    random = rng.random(count).tolist()
    return labels, perfect, random


class TestConfidenceIntervals:
    """Every AP carries a 95% interval; two configurations compare by a paired bootstrap."""

    def test_average_precision_carries_an_interval_around_it(self):
        labels, _perfect, random = _perfect_and_random()

        evaluation = eval_relevance.evaluate(random, labels, resamples=200)

        ap = evaluation.average_precision
        assert ap.interval.confidence == 0.95
        assert ap.interval.low < ap.value < ap.interval.high
        assert evaluation.comparison is None

    def test_identical_score_vectors_give_a_difference_interval_of_zero(self):
        labels, _perfect, random = _perfect_and_random()

        evaluation = eval_relevance.evaluate(
            random, labels, baseline_scores=list(random), resamples=200
        )

        comparison = evaluation.comparison
        assert comparison is not None
        assert comparison.baseline == evaluation.average_precision
        assert comparison.difference.value == 0.0
        assert comparison.difference.interval.low == 0.0
        assert comparison.difference.interval.high == 0.0
        assert not comparison.difference.interval.excludes_zero()

    def test_perfect_scorer_against_random_scorer_excludes_zero(self):
        labels, perfect, random = _perfect_and_random()

        evaluation = eval_relevance.evaluate(perfect, labels, baseline_scores=random, resamples=200)

        comparison = evaluation.comparison
        assert comparison is not None
        assert evaluation.average_precision.value == 1.0
        # A random ranking of 20 relevant in 60 lands near the base rate of 1/3.
        assert comparison.baseline.value < 0.6
        assert comparison.difference.value == pytest.approx(1.0 - comparison.baseline.value)
        assert comparison.difference.interval.low > 0.0
        assert comparison.difference.interval.excludes_zero()

    def test_the_same_seed_gives_the_same_interval_and_resamples_is_a_parameter(self):
        labels, perfect, random = _perfect_and_random()

        def run(seed: int, resamples: int):
            return eval_relevance.evaluate(
                perfect, labels, baseline_scores=random, resamples=resamples, seed=seed
            )

        first, again, other = run(5, 150), run(5, 150), run(6, 150)
        assert first.comparison == again.comparison
        assert first.average_precision == again.average_precision
        assert first.comparison != other.comparison
        assert (first.bootstrap.resamples, first.bootstrap.seed) == (150, 5)
        assert first.bootstrap.kept + first.bootstrap.skipped == 150

    def test_a_draw_with_no_relevant_item_is_dropped_not_scored(self):
        # One relevant item in eight: about a third of the draws miss it.
        labels = [index == 0 for index in range(8)]
        scores = [0.9, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7]

        evaluation = eval_relevance.evaluate(scores, labels, resamples=300)

        assert evaluation.bootstrap.skipped > 0
        assert evaluation.bootstrap.kept + evaluation.bootstrap.skipped == 300
        assert evaluation.average_precision.interval.low == 1.0

    def test_baseline_scores_must_score_the_same_items(self):
        labels, perfect, _random = _perfect_and_random()

        with pytest.raises(ValueError, match="baseline"):
            eval_relevance.evaluate(perfect, labels, baseline_scores=perfect[:-1])


def _golden_encoder(*, separates: bool, seed: int = 0):
    """Encodes the golden set's query as the first basis vector.

    With separates, relevant texts land near the query and the rest away from
    it; without, every text lands at the same distance plus noise, so the
    ranking is random.
    """
    topic, items = eval_relevance.load_golden(GOLDEN)
    query = eval_relevance.QUERY_BUILDERS["joined"](topic)
    relevant = {item.text for item in items if item.relevant} if separates else set()
    inner = _fake_encoder(relevant, seed=seed)

    def encode(texts: list[str]) -> np.ndarray:
        if texts == [query]:
            vector = np.zeros(384)
            vector[0] = 1.0
            return vector[None, :]
        return inner(texts)

    return encode


class TestRun:
    def test_runs_over_the_golden_set_with_a_mocked_encoder(self):
        topic, items = eval_relevance.load_golden(GOLDEN)
        relevant = [item for item in items if item.relevant]
        query = eval_relevance.QUERY_BUILDERS["joined"](topic)
        candidate = eval_relevance.Configuration(
            model="fake", encode=_golden_encoder(separates=True)
        )

        output = eval_relevance.run(GOLDEN, candidate, resamples=200)

        assert "model: fake" in output
        assert f"query: {query}" in output
        assert f"items: {len(items)}, relevant: {len(relevant)}" in output
        # The fake encoder separates the labels perfectly, in every draw too.
        assert "average precision: 1.000 (95% CI 1.000 to 1.000)" in output
        assert "bootstrap: 200 resamples of items, seed 0" in output
        assert "baseline" not in output
        assert "calibration rule" in output
        assert "0.350" in output

    def test_compares_a_perfect_configuration_against_a_random_one(self):
        candidate = eval_relevance.Configuration(
            model="fake-good", encode=_golden_encoder(separates=True)
        )
        baseline = eval_relevance.Configuration(
            model="fake-random",
            encode=_golden_encoder(separates=False, seed=1),
            options=eval_relevance.ScoringOptions(passage_prefix="p: "),
        )

        output = eval_relevance.run(GOLDEN, candidate, baseline=baseline, resamples=200, seed=4)
        lines = output.splitlines()

        assert "model: fake-good" in lines
        assert "baseline model: fake-random" in lines
        assert "baseline prefixes: query '', passage 'p: '" in lines
        assert any(line.startswith("baseline average precision: 0.") for line in lines)
        (difference,) = [line for line in lines if line.startswith("AP difference")]
        assert difference.startswith("AP difference (candidate - baseline): +0.")
        assert difference.endswith(", interval excludes zero")
        assert "bootstrap: 200 paired resamples of items, seed 4" in lines

    def test_identical_configurations_differ_by_zero(self):
        configuration = eval_relevance.Configuration(
            model="fake", encode=_golden_encoder(separates=False)
        )

        output = eval_relevance.run(GOLDEN, configuration, baseline=configuration, resamples=100)

        assert (
            "AP difference (candidate - baseline): +0.000 (95% CI +0.000 to +0.000),"
            " interval includes zero" in output
        )

    def test_render_states_draws_dropped_for_holding_no_relevant_item(self):
        labels = [index == 0 for index in range(8)]
        scores = [0.9, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7]
        evaluation = eval_relevance.evaluate(scores, labels, resamples=300)

        output = eval_relevance.render(evaluation, header=["model: m"], calibrated_cutoff=None)

        skipped = evaluation.bootstrap.skipped
        assert (
            f"bootstrap: 300 resamples of items, seed 0,"
            f" {skipped} dropped for holding no relevant item" in output
        )


class TestTokenWindows:
    def test_overlapping_windows_cover_every_token(self):
        assert eval_relevance.token_windows(10, size=4, stride=2) == [
            (0, 4),
            (2, 6),
            (4, 8),
            (6, 10),
        ]

    def test_last_window_is_pulled_back_to_end_on_the_final_token(self):
        assert eval_relevance.token_windows(11, size=4, stride=3) == [
            (0, 4),
            (3, 7),
            (6, 10),
            (7, 11),
        ]

    def test_text_shorter_than_one_window_is_one_window(self):
        assert eval_relevance.token_windows(3, size=4, stride=2) == [(0, 3)]

    def test_empty_text_has_no_window(self):
        assert eval_relevance.token_windows(0, size=4, stride=2) == []


def _table_encoder(table: dict[str, list[float]]):
    """Encode only the strings in `table`, so a test sees exactly what was encoded."""

    def encode(texts: list[str]) -> np.ndarray:
        return np.asarray([_unit(np.asarray(table[text], dtype=float)) for text in texts])

    return encode


def _split_words(text: str) -> list[str]:
    return text.split()


class TestScoreItems:
    ITEM = eval_relevance.GoldenItem(title="t", text="a b", relevant=True)
    TABLE = {
        "query: Q": [1.0, 0.0, 0.0],
        "passage: a b": [0.6, 0.8, 0.0],
        "passage: a": [1.0, 0.0, 0.0],
        "passage: b": [0.0, 1.0, 0.0],
    }

    def _score(self, scoring: str) -> float:
        options = eval_relevance.ScoringOptions(
            scoring=scoring, query_prefix="query: ", passage_prefix="passage: "
        )
        (score,) = eval_relevance.score_items(
            [self.ITEM],
            "Q",
            _table_encoder(self.TABLE),
            options=options,
            chunker=_split_words,
        )
        return score

    def test_whole_scores_the_prefixed_text_against_the_prefixed_query(self):
        assert self._score("whole") == pytest.approx(0.6)

    def test_best_chunk_takes_the_closest_chunk(self):
        assert self._score("best-chunk") == pytest.approx(1.0)

    def test_mean_chunk_scores_the_normalised_mean_of_chunk_vectors(self):
        assert self._score("mean-chunk") == pytest.approx(1 / np.sqrt(2))

    def test_translation_is_scored_when_asked_and_present(self):
        hindi = eval_relevance.GoldenItem(
            title="t", text="क ख", relevant=True, language="hi", translated_text="b"
        )
        english = eval_relevance.GoldenItem(title="t", text="a", relevant=True)
        options = eval_relevance.ScoringOptions(text="translation")
        table = {"Q": [1.0, 0.0, 0.0], "a": [1.0, 0.0, 0.0], "b": [0.0, 1.0, 0.0]}

        scores = eval_relevance.score_items(
            [hindi, english], "Q", _table_encoder(table), options=options
        )

        # The Hindi item is scored on its translation, the English one on its text.
        assert scores == pytest.approx([0.0, 1.0])

    def test_chunked_scoring_without_a_chunker_is_refused(self):
        with pytest.raises(ValueError, match="chunker"):
            eval_relevance.score_items(
                [self.ITEM],
                "Q",
                _table_encoder(self.TABLE),
                options=eval_relevance.ScoringOptions(scoring="best-chunk"),
            )


class TestBestF1AndDistribution:
    SCORES = [0.5, 0.45, 0.4, 0.2, 0.1]
    LABELS = [True, False, True, False, False]

    def test_best_f1_cutoff_is_found_among_the_observed_scores(self):
        evaluation = eval_relevance.evaluate(self.SCORES, self.LABELS)

        # At 0.4 both relevant items pass with one false positive: P 2/3, R 1.
        best = evaluation.best_f1
        assert best.cutoff == pytest.approx(0.4)
        assert best.precision == pytest.approx(2 / 3)
        assert best.recall == 1.0
        assert best.f1 == pytest.approx(0.8)

    def test_score_distribution_per_label(self):
        evaluation = eval_relevance.evaluate(self.SCORES, self.LABELS)

        assert evaluation.relevant_scores.p50 == pytest.approx(0.45)
        assert evaluation.relevant_scores.p10 == pytest.approx(0.41)
        assert evaluation.irrelevant_scores.p50 == pytest.approx(0.2)
        assert evaluation.irrelevant_scores.p90 == pytest.approx(0.4)

    def test_render_reports_best_f1_and_distribution(self):
        evaluation = eval_relevance.evaluate(self.SCORES, self.LABELS)

        output = eval_relevance.render(evaluation, header=["model: fake"], calibrated_cutoff=None)

        assert "best F1 0.800 at cutoff 0.400 (precision 0.667, recall 1.000)" in output
        assert "relevant   p10 0.410  p50 0.450  p90 0.490" in output
        assert "irrelevant p10 0.120  p50 0.200  p90 0.400" in output


class _WhitespaceTokenizer:
    """Stands in for a Hugging Face fast tokenizer: one token per word."""

    def __call__(self, text, *, add_special_tokens, return_offsets_mapping):
        assert add_special_tokens is False and return_offsets_mapping is True
        offsets, start = [], None
        for index, char in enumerate(text + " "):
            if char.isspace():
                if start is not None:
                    offsets.append((start, index))
                    start = None
            elif start is None:
                start = index
        return {"offset_mapping": offsets}


class TestTokenizerChunker:
    def test_chunks_are_slices_of_the_original_text_by_token_window(self):
        chunker = eval_relevance.tokenizer_chunker(_WhitespaceTokenizer(), chunk_tokens=3, stride=2)

        assert chunker("one two  three four five") == [
            "one two  three",
            "three four five",
        ]

    def test_text_with_no_tokens_is_one_empty_chunk(self):
        chunker = eval_relevance.tokenizer_chunker(_WhitespaceTokenizer(), chunk_tokens=3, stride=2)

        assert chunker("   ") == [""]


class TestCommandLine:
    def test_flags_become_the_candidate_configuration(self):
        args = eval_relevance.build_parser().parse_args(
            [
                "set.jsonl",
                "--model",
                "intfloat/multilingual-e5-small",
                "--max-seq-length",
                "512",
                "--query-prefix",
                "query: ",
                "--passage-prefix",
                "passage: ",
                "--text",
                "translation",
                "--scoring",
                "best-chunk",
                "--chunk-tokens",
                "200",
            ]
        )

        candidate, baseline = eval_relevance.specs_from_args(args)

        assert candidate == eval_relevance.ConfigurationSpec(
            model="intfloat/multilingual-e5-small",
            query_builder="joined",
            options=eval_relevance.ScoringOptions(
                text="translation",
                scoring="best-chunk",
                query_prefix="query: ",
                passage_prefix="passage: ",
            ),
            max_seq_length=512,
            chunk_tokens=200,
        )
        assert baseline is None
        assert (args.resamples, args.seed) == (eval_relevance.DEFAULT_RESAMPLES, 0)

    def test_baseline_flags_describe_a_second_configuration_with_its_own_defaults(self):
        args = eval_relevance.build_parser().parse_args(
            [
                "set.jsonl",
                "--model",
                "intfloat/multilingual-e5-small",
                "--query-prefix",
                "query: ",
                "--baseline-scoring",
                "whole",
                "--baseline-query",
                "name",
                "--resamples",
                "500",
                "--seed",
                "3",
            ]
        )

        candidate, baseline = eval_relevance.specs_from_args(args)

        # A baseline flag left out takes its default, not the candidate's value.
        assert baseline == eval_relevance.ConfigurationSpec(
            model=None,
            query_builder="name",
            options=eval_relevance.ScoringOptions(scoring="whole"),
            max_seq_length=None,
            chunk_tokens=None,
        )
        assert candidate.options.query_prefix == "query: "
        assert (args.resamples, args.seed) == (500, 3)

    def test_run_states_the_configuration_it_measured(self):
        topic, items = eval_relevance.load_golden(GOLDEN)
        options = eval_relevance.ScoringOptions(scoring="best-chunk", passage_prefix="p: ")

        output = eval_relevance.run(
            GOLDEN,
            eval_relevance.Configuration(
                model="fake",
                encode=_fake_encoder(set()),
                options=options,
                chunker=_split_words,
                max_seq_length=512,
            ),
            resamples=50,
        )

        assert "max tokens: 512, text: original, scoring: best-chunk" in output
        assert "prefixes: query '', passage 'p: '" in output
