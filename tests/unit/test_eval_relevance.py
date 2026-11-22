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

        output = eval_relevance.render(evaluation, model="fake", query="q", calibrated_cutoff=None)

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
    def test_flags_become_scoring_options(self):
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

        assert eval_relevance.options_from_args(args) == eval_relevance.ScoringOptions(
            text="translation",
            scoring="best-chunk",
            query_prefix="query: ",
            passage_prefix="passage: ",
        )
        assert (args.max_seq_length, args.chunk_tokens) == (512, 200)

    def test_run_states_the_configuration_it_measured(self):
        topic, items = eval_relevance.load_golden(GOLDEN)
        options = eval_relevance.ScoringOptions(scoring="best-chunk", passage_prefix="p: ")

        output = eval_relevance.run(
            GOLDEN,
            model="fake",
            query_builder="joined",
            encode=_fake_encoder(set()),
            options=options,
            chunker=_split_words,
            max_seq_length=512,
        )

        assert "max tokens: 512, text: original, scoring: best-chunk" in output
        assert "prefixes: query '', passage 'p: '" in output
