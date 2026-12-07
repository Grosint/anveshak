"""The clustering eval harness measures what it claims to.

Metrics are checked against worked examples done by hand. The threshold sweep
runs the analyst's real find_narrative_clusters on hand-built vectors; the
real model comparison runs inside the analyst container; its results go in
hardware.md.
"""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, NoReturn

import numpy as np
import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "eval_clustering.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("eval_clustering", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["eval_clustering"] = module
    spec.loader.exec_module(module)
    return module


eval_clustering = _load_script()
eval_relevance = eval_clustering.eval_relevance

# Four unit vectors in 2D. Pairwise cosines:
# 0-1 0.80, 0-2 0.60, 0-3 0.00, 1-2 0.96, 1-3 0.60, 2-3 0.80
VECTORS = np.array([[1.0, 0.0], [0.8, 0.6], [0.6, 0.8], [0.0, 1.0]])


class TestPairAuc:
    def test_worked_example_over_all_pairs(self):
        # One same-story pair (0-1, 0.80) against five others:
        # above 0.60, 0.00, 0.60; tied with 0.80; below 0.96.
        auc = eval_clustering.pair_auc(VECTORS @ VECTORS.T, ["A", "A", "B", None])

        assert auc == pytest.approx((3 + 0.5) / 5)

    def test_cross_language_counts_only_pairs_across_languages(self):
        # Cross-language pairs: 0-1 same story (0.80); 0-3, 1-2, 2-3 not.
        auc = eval_clustering.pair_auc(
            VECTORS @ VECTORS.T,
            ["A", "A", "B", None],
            languages=["en", "hi", "en", "hi"],
            cross_language=True,
        )

        assert auc == pytest.approx((1 + 0.5) / 3)

    def test_no_same_story_pair_gives_no_auc(self):
        assert eval_clustering.pair_auc(VECTORS @ VECTORS.T, ["A", "B", None, None]) is None

    def test_unlabelled_items_never_pair_with_each_other(self):
        # Two one-offs are different stories even though both are None.
        auc = eval_clustering.pair_auc(
            np.array([[1.0, 0.9, 0.1], [0.9, 1.0, 0.1], [0.1, 0.1, 1.0]]), [None, None, None]
        )

        assert auc is None


class TestPartitionAgreement:
    def test_worked_example(self):
        # Truth: {0,1} {2,3} {4}. Predicted cluster {0,1,2}; 3 and 4 alone.
        agreement = eval_clustering.partition_agreement({7: [0, 1, 2]}, ["A", "A", "B", "B", None])

        # Predicted pairs 0-1 0-2 1-2, true pairs 0-1 2-3, one in common.
        assert agreement.precision == pytest.approx(1 / 3)
        assert agreement.recall == pytest.approx(1 / 2)
        assert agreement.f1 == pytest.approx(0.4)
        # ARI: index 1, expected 2*3/10, max (2+3)/2.
        assert agreement.adjusted_rand == pytest.approx((1 - 0.6) / (2.5 - 0.6))

    def test_perfect_partition(self):
        agreement = eval_clustering.partition_agreement(
            {0: [0, 1], 1: [2, 3]}, ["A", "A", "B", "B", None]
        )

        assert (agreement.precision, agreement.recall, agreement.f1) == (1.0, 1.0, 1.0)
        assert agreement.adjusted_rand == pytest.approx(1.0)

    def test_no_predicted_cluster_has_no_precision(self):
        agreement = eval_clustering.partition_agreement({}, ["A", "A", None])

        assert agreement.precision is None
        assert agreement.recall == 0.0
        assert agreement.f1 == 0.0


class TestSweep:
    def test_runs_the_analyst_clustering_at_each_threshold(self):
        # Two tight pairs, from different stories, far from each other.
        vectors = np.array([[1.0, 0.0], [0.99, 0.141], [0.0, 1.0], [0.141, 0.99]])
        vectors = vectors / np.linalg.norm(vectors, axis=1, keepdims=True)

        results = eval_clustering.sweep(
            vectors,
            ["A", "A", "B", "B"],
            source_ids=["s1", "s2", "s1", "s2"],
            thresholds=[0.9, 0.999],
        )

        at_090, at_0999 = results
        assert at_090.threshold == 0.9
        assert at_090.clusters == 2
        assert at_090.agreement.f1 == 1.0
        # Nothing is that similar, so no cluster forms.
        assert at_0999.clusters == 0
        assert at_0999.agreement.precision is None

    def test_each_threshold_is_run_once_per_seed_and_is_reproducible(self):
        rng = np.random.default_rng(7)
        base = rng.normal(size=(3, 16))
        vectors = np.vstack([b + rng.normal(0, 0.35, (6, 16)) for b in base])
        vectors = vectors / np.linalg.norm(vectors, axis=1, keepdims=True)
        stories = [f"s{i // 6}" for i in range(18)]
        sources = [f"src{i}" for i in range(18)]

        first = eval_clustering.sweep(
            vectors, stories, source_ids=sources, thresholds=[0.3], seeds=(0, 1, 2)
        )
        again = eval_clustering.sweep(
            vectors, stories, source_ids=sources, thresholds=[0.3], seeds=(0, 1, 2)
        )

        assert first == again
        (row,) = first
        assert row.seeds == 3
        assert row.f1_min <= row.agreement.f1

    def test_sweep_leaves_the_analyst_setting_as_it_found_it(self):
        from anveshak.analyst.settings import settings

        before = settings.clustering_similarity_threshold
        eval_clustering.sweep(
            VECTORS, ["A", "A", "B", "B"], source_ids=["a", "b", "c", "d"], thresholds=[0.1]
        )

        assert settings.clustering_similarity_threshold == before


def _write_golden(path):
    import json

    path.with_suffix(".topic.json").write_text(
        json.dumps({"name": "T", "keywords": ["k"]}), encoding="utf-8"
    )
    rows = [
        ("a1", "en", "A", True),
        ("a2", "hi", "A", True),
        ("b1", "en", "B", True),
        ("b2", "en", "B", True),
        ("c1", "en", "C", False),
        ("c2", "hi", "C", False),
    ]
    path.write_text(
        "\n".join(
            json.dumps(
                {
                    "title": text,
                    "text": text,
                    "relevant": relevant,
                    "language": language,
                    "story_id": story,
                    "source_id": f"src-{text}",
                }
            )
            for text, language, story, relevant in rows
        ),
        encoding="utf-8",
    )


TABLE = {
    "a1": [1, 0, 0],
    "a2": [0.99, 0.141, 0],
    "b1": [0, 1, 0],
    "b2": [0.141, 0.99, 0],
    "c1": [0, 0, 1],
    "c2": [0, 0.141, 0.99],
}


def _table_encode(seen: list[str]):
    def encode(texts):
        seen.extend(texts)
        vectors = np.asarray([TABLE[text.removeprefix("query: ")] for text in texts], dtype=float)
        return vectors / np.linalg.norm(vectors, axis=1, keepdims=True)

    return encode


def _configuration(
    encode: Callable[[list[str]], np.ndarray], model: str = "fake", weight: float = 0.0
) -> Any:  # eval_clustering.ClusterConfiguration
    return eval_clustering.ClusterConfiguration(
        embedding=eval_relevance.Configuration(model=model, encode=encode, max_seq_length=512),
        entity_blend_weight=weight,
    )


def _same_vector_encode(texts: list[str]) -> np.ndarray:
    # Every item looks alike, so everything clusters together.
    return np.ones((len(texts), 3)) / np.sqrt(3)


class TestRun:
    def _run(self, tmp_path, items: str = "relevant", **kwargs) -> str:
        golden = tmp_path / "set.jsonl"
        _write_golden(golden)
        kwargs.setdefault("candidate", _configuration(_table_encode([])))
        return eval_clustering.run(golden, thresholds=[0.9], items=items, resamples=200, **kwargs)

    def test_reports_auc_and_sweep_for_the_relevant_items_only(self, tmp_path):
        seen: list[str] = []

        output = self._run(tmp_path, candidate=_configuration(_table_encode(seen)))

        assert not {"c1", "c2"} & set(seen)
        assert "items: 4 (relevant), stories with 2+ items: 2" in output
        assert "same-story pair AUC, all pairs: 1.000" in output
        # Cross-language pairs: a1-a2 same story, a2-b1 and a2-b2 not.
        assert "same-story pair AUC, cross-language pairs: 1.000" in output

    def test_all_items_brings_in_the_off_topic_stories(self, tmp_path):
        seen: list[str] = []

        output = self._run(tmp_path, "all", candidate=_configuration(_table_encode(seen)))

        assert {"c1", "c2"} <= set(seen)
        assert "items: 6 (all), stories with 2+ items: 3" in output

    def test_reports_best_f1_with_its_interval_over_resampled_stories(self, tmp_path):
        output = self._run(tmp_path)

        # Every redraw of whole stories still clusters perfectly.
        assert "best F1 1.000 (95% CI 1.000 to 1.000) at threshold 0.900" in output
        assert "bootstrap: 200 resamples of stories, seed 0" in output
        assert "difference" not in output

    def test_a_worse_baseline_shows_in_the_difference(self, tmp_path):
        output = self._run(tmp_path, baseline=_configuration(_same_vector_encode, "flat"))

        assert "baseline model: flat" in output
        # One cluster of a1 a2 b1 b2: 6 predicted pairs, 2 true, 2 in both.
        assert "baseline best F1 0.500 (95% CI" in output
        assert "best F1 difference (candidate - baseline): +0.500 (95% CI" in output
        assert "bootstrap: 200 paired resamples of stories, seed 0" in output

    def test_identical_configurations_differ_by_an_interval_at_zero(self, tmp_path):
        flat = _configuration(_same_vector_encode, "flat")

        output = self._run(tmp_path, "all", candidate=flat, baseline=flat)

        # Alone, the best F1 swings with the draw: one cluster of all six items
        # scores 1/3 on the full set and 1.0 on a draw of one story.
        assert "best F1 0.333 (95% CI 0.333 to 1.000)" in output
        # Paired, the two configurations swing together.
        assert (
            "best F1 difference (candidate - baseline): +0.000 (95% CI +0.000 to +0.000),"
            " interval includes zero"
        ) in output

    def test_the_same_seed_gives_the_same_interval(self, tmp_path):
        baseline = _configuration(_same_vector_encode, "flat")

        first = self._run(tmp_path, "all", baseline=baseline, seed=5)
        again = self._run(tmp_path, "all", baseline=baseline, seed=5)

        assert first == again


class TestStoryUnits:
    def test_resampling_draws_whole_stories(self):
        story_ids = ["A", None, "B", "A", "C", "B", None, "A"]
        units = eval_clustering.story_units(story_ids)
        draws: list[np.ndarray] = []

        def record(indices: np.ndarray) -> float:
            draws.append(indices.copy())
            return 0.0

        eval_clustering.eval_bootstrap.bootstrap(units, record, resamples=200, seed=3)

        members = {"A": [0, 3, 7], "B": [2, 5], "C": [4]}
        for indices in draws[1:]:
            counts = np.bincount(indices, minlength=len(story_ids))
            for items in members.values():
                # Every item of a story is drawn the same number of times.
                assert len(set(counts[items])) == 1

    def test_each_one_off_is_a_story_of_its_own(self):
        units = eval_clustering.story_units(["A", None, "A", None])

        assert sorted(map(sorted, units)) == [[0, 2], [1], [3]]


class TestBestF1Statistic:
    STORIES = ["A", "A", "B", "B", None]

    def test_a_story_drawn_twice_counts_its_pairs_without_pairing_an_item_with_itself(self):
        # Predicted cluster {0,1,2}. Story A drawn twice, B and the one-off once.
        # As copies 0 1 0' 1' 2 3 4, less the two pairs of an item with its copy:
        # predicted pairs C(5,2) - 2 = 8, true pairs (C(4,2) - 2) + 1 = 5,
        # pairs in both C(4,2) - 2 = 4, so F1 = 2 * 4 / (8 + 5).
        runs = eval_clustering.ClusterRuns(
            thresholds=(0.5,),
            seeds=(0,),
            partitions=(({7: [0, 1, 2]},),),
            similarity=np.eye(5),
        )
        statistic = eval_clustering.best_f1_statistic(runs, self.STORIES)

        assert statistic(np.array([0, 1, 0, 1, 2, 3, 4])) == pytest.approx(8 / 13)

    def test_full_set_averages_the_seeds_and_takes_the_best_threshold(self):
        # F1 of {0,1,2} is 0.4 (TestPartitionAgreement), of {0,1} {2,3} 1.0, of no
        # cluster 0. Seed means: 0.7 at 0.5, 0.2 at 0.6.
        runs = eval_clustering.ClusterRuns(
            thresholds=(0.5, 0.6),
            seeds=(0, 1),
            partitions=(
                ({7: [0, 1, 2]}, {0: [0, 1], 1: [2, 3]}),
                ({}, {7: [0, 1, 2]}),
            ),
            similarity=np.eye(5),
        )
        statistic = eval_clustering.best_f1_statistic(runs, self.STORIES)

        assert statistic(np.arange(5)) == pytest.approx(0.7)


@pytest.fixture
def loaded_models(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int | None]]:
    """The (model, max_seq_length) of every model main loads, served by the table.

    The analyst's NER is the fake one, so no spaCy model is needed.
    """
    calls: list[tuple[str, int | None]] = []

    def load_embedder(
        model: str, *, max_seq_length: int | None, chunk_tokens: int | None
    ) -> tuple[Callable[[list[str]], np.ndarray], None, int]:
        calls.append((model, max_seq_length))
        return _table_encode([]), None, max_seq_length or 256

    monkeypatch.setattr(eval_clustering.eval_relevance, "load_embedder", load_embedder)
    monkeypatch.setattr(eval_clustering, "analyst_ner", lambda: FAKE_NER)
    return calls


class TestMain:
    @pytest.fixture
    def loaded(self, loaded_models: list[tuple[str, int | None]]) -> list[tuple[str, int | None]]:
        return loaded_models

    def _golden(self, tmp_path) -> str:
        golden = tmp_path / "set.jsonl"
        _write_golden(golden)
        return str(golden)

    def test_prints_best_f1_with_its_interval(self, tmp_path, capsys, loaded):
        code = eval_clustering.main(
            [self._golden(tmp_path), "--model", "m", "--resamples", "50", "--seed", "4"]
        )

        output = capsys.readouterr().out
        assert code == 0
        assert loaded == [("m", None)]
        assert "best F1 1.000 (95% CI 1.000 to 1.000)" in output
        assert "bootstrap: 50 resamples of stories, seed 4" in output
        assert "baseline" not in output

    def test_a_baseline_flag_compares_against_a_second_configuration(
        self, tmp_path, capsys, loaded
    ):
        eval_clustering.main(
            [
                self._golden(tmp_path),
                "--model",
                "m",
                "--max-seq-length",
                "512",
                "--item-prefix",
                "query: ",
                "--baseline-model",
                "m",
                "--resamples",
                "50",
            ]
        )

        output = capsys.readouterr().out
        # The baseline takes the default length and prefix, not the candidate's.
        assert loaded == [("m", 512), ("m", None)]
        assert "item prefix: 'query: '" in output
        assert "baseline item prefix: ''" in output
        assert "best F1 difference (candidate - baseline): +0.000" in output
        assert "50 paired resamples of stories" in output


# Fingerprints are MinHash signatures; equal positions over the length estimate Jaccard.
SAME = list(range(128))
OTHER = list(range(1000, 1128))


class TestEntityBlend:
    # 0-1 cosine 0.99, 2-3 cosine 0.99, across the pairs near 0.
    VECTORS = np.array([[1.0, 0.0], [0.99, 0.141], [0.0, 1.0], [0.141, 0.99]])

    def _vectors(self) -> np.ndarray:
        return self.VECTORS / np.linalg.norm(self.VECTORS, axis=1, keepdims=True)

    def test_similarity_blends_cosine_with_entity_overlap(self):
        runs = eval_clustering.run_clustering(
            self._vectors(),
            source_ids=["s1", "s2", "s3", "s4"],
            fingerprints=[SAME, SAME, SAME, OTHER],
            entity_blend_weight=0.3,
            thresholds=[0.9],
            seeds=(0,),
        )

        cosine = float(self._vectors()[0] @ self._vectors()[1])
        # Shared entities: 0.7 * cosine + 0.3 * 1.0; disjoint: 0.7 * cosine + 0.
        assert runs.similarity[0, 1] == pytest.approx(0.7 * cosine + 0.3)
        assert runs.similarity[2, 3] == pytest.approx(0.7 * cosine)
        assert runs.entity_blend_weight == 0.3

    def test_an_item_with_no_entities_falls_back_to_cosine(self):
        runs = eval_clustering.run_clustering(
            self._vectors(),
            source_ids=["s1", "s2", "s3", "s4"],
            fingerprints=[SAME, SAME, None, OTHER],
            entity_blend_weight=0.3,
            thresholds=[0.9],
            seeds=(0,),
        )

        cosine = float(self._vectors()[2] @ self._vectors()[3])
        assert runs.similarity[2, 3] == pytest.approx(cosine)
        # 2-3 stays above 0.9 on cosine alone, so its pair still clusters.
        assert sorted(map(sorted, runs.partitions[0][0].values())) == [[0, 1], [2, 3]]

    def test_the_partition_is_the_analysts_on_the_same_rows(self):
        from anveshak.analyst.clustering import EmbeddingRow, find_narrative_clusters
        from anveshak.analyst.settings import settings

        rng = np.random.default_rng(11)
        base = rng.normal(size=(3, 16))
        vectors = np.vstack([b + rng.normal(0, 0.5, (6, 16)) for b in base])
        vectors = vectors / np.linalg.norm(vectors, axis=1, keepdims=True)
        sources = [f"src{i}" for i in range(18)]
        # Through the eval's own fingerprinting: the analyst's MinHash over
        # three entity sets, one of them empty, so a third take the fallback.
        entities = [["Delhi", "RBI"], ["Mumbai"], []]
        ner = eval_clustering.NER(
            name="fake", entity_texts=lambda text, _lang: entities[int(text) % 3]
        )
        fingerprints = eval_clustering.entity_fingerprints(
            [_item(str(i), language="en") for i in range(18)], text="original", ner=ner
        )
        assert fingerprints[2] is None

        runs = eval_clustering.run_clustering(
            vectors,
            source_ids=sources,
            fingerprints=fingerprints,
            entity_blend_weight=settings.entity_blend_weight,
            thresholds=[settings.clustering_similarity_threshold],
            seeds=(3,),
        )

        rows = [
            EmbeddingRow(content_item_id=str(i), vector=v, source_id=s, entity_minhash=m)
            for i, (v, s, m) in enumerate(zip(vectors, sources, fingerprints, strict=True))
        ]
        with eval_clustering._leiden_seed(3):
            expected, _edges = find_narrative_clusters(rows)
        assert runs.partitions[0][0] == expected
        assert expected

    def test_weight_zero_is_cosine_only_whatever_the_fingerprints(self):
        runs = eval_clustering.run_clustering(
            self._vectors(),
            source_ids=["s1", "s2", "s3", "s4"],
            fingerprints=[SAME, SAME, SAME, OTHER],
            entity_blend_weight=0.0,
            thresholds=[0.9],
            seeds=(0,),
        )

        np.testing.assert_allclose(runs.similarity, self._vectors() @ self._vectors().T)

    def test_a_blend_weight_with_no_fingerprints_is_refused(self):
        with pytest.raises(ValueError, match="fingerprints"):
            eval_clustering.run_clustering(
                self._vectors(),
                source_ids=["s1", "s2", "s3", "s4"],
                entity_blend_weight=0.3,
                thresholds=[0.9],
            )

    def test_the_analyst_weight_is_left_as_found(self):
        from anveshak.analyst.settings import settings

        before = settings.entity_blend_weight
        eval_clustering.run_clustering(
            self._vectors(),
            source_ids=["s1", "s2", "s3", "s4"],
            fingerprints=[SAME, SAME, SAME, OTHER],
            entity_blend_weight=0.9,
            thresholds=[0.9],
            seeds=(0,),
        )

        assert settings.entity_blend_weight == before


def _item(text: str, *, translated: str | None = None, language: str = "hi"):
    return eval_relevance.GoldenItem(
        title=text, text=text, relevant=True, language=language, translated_text=translated
    )


class TestFingerprints:
    def test_ner_reads_the_text_that_is_embedded(self):
        seen: list[tuple[str, str]] = []

        def entity_texts(text: str, language: str) -> list[str]:
            seen.append((text, language))
            return ["Delhi"]

        ner = eval_clustering.NER(name="fake", entity_texts=entity_texts)
        items = [_item("मूल", translated="translated"), _item("plain", language="en")]

        eval_clustering.entity_fingerprints(items, text="translation", ner=ner)
        eval_clustering.entity_fingerprints(items, text="original", ner=ner)

        # The translation is English, as the analyst reads it; the original keeps its language.
        assert seen == [
            ("translated", "en"),
            ("plain", "en"),
            ("मूल", "hi"),
            ("plain", "en"),
        ]

    def test_fingerprint_is_the_analysts_minhash_of_the_entities(self):
        from anveshak.analyst.settings import settings

        table = {"a": ["Delhi", "AIIMS"], "b": ["aiims ", "delhi"], "c": ["Mumbai"], "d": []}
        ner = eval_clustering.NER(name="fake", entity_texts=lambda text, _lang: table[text])

        a, b, c, d = eval_clustering.entity_fingerprints(
            [_item(key, language="en") for key in "abcd"], text="original", ner=ner
        )

        assert len(a) == settings.minhash_num_perm
        # The analyst lowercases and strips entity text before hashing.
        assert a == b
        assert sum(x == y for x, y in zip(a, c, strict=True)) < len(a) / 4
        # No entity, no fingerprint: the item takes the cosine-only fallback.
        assert d is None


class TestAnalystNer:
    def test_runs_the_analysts_parse_entities(self, monkeypatch: pytest.MonkeyPatch):
        from anveshak.analyst import nlp

        calls: list[tuple[str, str]] = []

        def parse_entities(text: str, lang: str) -> list:
            calls.append((text, lang))
            return [
                nlp.EntityDTO("GPE", "Delhi", 1.0, lang),
                nlp.EntityDTO("ORG", "RBI", 1.0, lang),
            ]

        monkeypatch.setattr(nlp, "is_model_loaded", lambda lang: True)
        monkeypatch.setattr(nlp, "parse_entities", parse_entities)

        ner = eval_clustering.analyst_ner()

        assert ner.entity_texts("text", "en") == ["Delhi", "RBI"]
        assert calls == [("text", "en")]

    def test_a_language_with_no_model_gets_no_entities(self, monkeypatch: pytest.MonkeyPatch):
        from anveshak.analyst import nlp

        def parse_entities(text: str, lang: str) -> list:
            raise AssertionError("English NER run over a language it cannot read")

        monkeypatch.setattr(nlp, "is_model_loaded", lambda lang: lang == "en")
        monkeypatch.setattr(nlp, "parse_entities", parse_entities)

        assert eval_clustering.analyst_ner().entity_texts("मूल पाठ", "hi") == []

    def test_loads_the_model_when_not_loaded_and_names_it(self, monkeypatch: pytest.MonkeyPatch):
        from anveshak.analyst import nlp
        from anveshak.analyst.settings import settings

        loaded: list[bool] = []
        monkeypatch.setattr(nlp, "is_model_loaded", lambda lang: bool(loaded))
        monkeypatch.setattr(nlp, "load_models", lambda: loaded.append(True))

        ner = eval_clustering.analyst_ner()

        assert loaded == [True]
        assert ner.name.startswith(settings.spacy_en_model)


ENTITIES = {"a1": ["Delhi"], "a2": ["delhi"], "b1": ["RBI"], "b2": ["SEBI"], "c1": [], "c2": []}
FAKE_NER = eval_clustering.NER(name="fake-ner", entity_texts=lambda text, _lang: ENTITIES[text])


@pytest.fixture
def live_threshold(monkeypatch: pytest.MonkeyPatch) -> float:
    from anveshak.analyst.settings import settings

    monkeypatch.setattr(settings, "clustering_similarity_threshold", 0.55)
    return 0.55


class TestRunWithEntityBlend:
    def _run(self, tmp_path, **kwargs) -> str:
        golden = tmp_path / "set.jsonl"
        _write_golden(golden)
        kwargs.setdefault("candidate", _configuration(_table_encode([]), weight=0.3))
        return eval_clustering.run(golden, thresholds=[0.9], resamples=200, ner=FAKE_NER, **kwargs)

    def test_blend_moves_the_threshold_a_story_clusters_at(self, tmp_path, live_threshold):
        output = self._run(tmp_path)

        # a1-a2 share an entity: 0.7 * 0.99 + 0.3 = 0.993, over 0.9.
        # b1-b2 do not: 0.7 * 0.99 = 0.693, over 0.55 only.
        # At 0.9: one true pair of two found, F1 2 * 1 / (1 + 2).
        assert "    0.900       1.0        2.0      1.000   0.500  0.667" in output
        assert "    0.550       2.0        4.0      1.000   1.000  1.000" in output
        assert "best F1 1.000 (95% CI 1.000 to 1.000) at threshold 0.550" in output

    def test_reports_f1_and_recall_at_the_live_threshold(self, tmp_path, live_threshold):
        output = self._run(
            tmp_path, baseline=_configuration(_same_vector_encode, "flat", weight=0.0)
        )

        assert "live threshold 0.550: F1 1.000, recall 1.000" in output
        # The flat baseline puts all four in one cluster at every threshold.
        assert "baseline live threshold 0.550: F1 0.500, recall 1.000" in output
        assert (
            "0.550       2.0        4.0      1.000   1.000  1.000   1.000  +1.000  live" in output
        )

    def test_records_the_blend_ner_minhash_threshold_and_seeds(self, tmp_path, live_threshold):
        from anveshak.analyst.settings import settings

        output = self._run(
            tmp_path, baseline=_configuration(_same_vector_encode, "flat", weight=0.0)
        )

        assert "entity blend weight: 0.3" in output
        assert "baseline entity blend weight: 0.0" in output
        assert (
            f"entity fingerprints: NER fake-ner, MinHash {settings.minhash_num_perm} permutations"
            in output
        )
        assert "live clustering threshold: 0.550" in output
        assert "Leiden seeds: 0, 1, 2, 3, 4" in output
        assert "bootstrap: 200 paired resamples of stories, seed 0" in output

    def test_cosine_only_runs_load_no_ner(self, tmp_path, live_threshold, monkeypatch):
        def refuse() -> NoReturn:
            raise AssertionError("NER loaded for a cosine-only run")

        monkeypatch.setattr(eval_clustering, "analyst_ner", refuse)
        golden = tmp_path / "set.jsonl"
        _write_golden(golden)

        output = eval_clustering.run(
            golden, _configuration(_table_encode([])), thresholds=[0.9], resamples=50
        )

        assert "entity fingerprints: none, cosine only" in output

    def test_a_blended_run_loads_the_analysts_ner_by_default(
        self, tmp_path, live_threshold, monkeypatch
    ):
        monkeypatch.setattr(eval_clustering, "analyst_ner", lambda: FAKE_NER)
        golden = tmp_path / "set.jsonl"
        _write_golden(golden)

        output = eval_clustering.run(
            golden,
            _configuration(_table_encode([]), weight=0.3),
            thresholds=[0.9],
            resamples=50,
        )

        assert "entity fingerprints: NER fake-ner" in output

    def test_pair_auc_reads_the_blended_similarity(self, tmp_path, live_threshold):
        import json

        # Same story p1-p2 at cosine 0.60, below the different-story n1-n2 at 0.80.
        table = {
            "p1": [1.0, 0.0, 0.0],
            "p2": [0.6, 0.8, 0.0],
            "n1": [0.0, 0.0, 1.0],
            "n2": [0.0, 0.6, 0.8],
        }
        entities = {"p1": ["Delhi"], "p2": ["Delhi"], "n1": ["RBI"], "n2": ["SEBI"]}
        golden = tmp_path / "auc.jsonl"
        golden.with_suffix(".topic.json").write_text(json.dumps({"name": "T", "keywords": []}))
        golden.write_text(
            "\n".join(
                json.dumps(
                    {
                        "title": key,
                        "text": key,
                        "relevant": True,
                        "language": "en",
                        "story_id": {"p1": "P", "p2": "P", "n1": "Q", "n2": "R"}[key],
                        "source_id": key,
                    }
                )
                for key in table
            )
        )

        def encode(texts: list[str]) -> np.ndarray:
            return np.asarray([table[text] for text in texts])

        ner = eval_clustering.NER(name="fake", entity_texts=lambda text, _lang: entities[text])

        def auc(weight: float) -> str:
            output = eval_clustering.run(
                golden,
                _configuration(encode, weight=weight),
                thresholds=[0.9],
                resamples=20,
                ner=ner,
            )
            (line,) = [line for line in output.splitlines() if "AUC, all pairs" in line]
            return line.rsplit(" ", 1)[1]

        # Cosine: the one positive (0.60) beats p2-n2 (0.48) and three zeros,
        # loses to n1-n2 (0.80). Blended at 0.3: 0.72 against 0.56, 0.336 and zeros.
        assert auc(0.0) == "0.800"
        assert auc(0.3) == "1.000"


class TestMainEntityBlend:
    @pytest.fixture(autouse=True)
    def _fakes(self, loaded_models: list[tuple[str, int | None]], live_threshold: float) -> None:
        pass

    def _main(self, tmp_path, capsys, *flags: str) -> str:
        golden = tmp_path / "set.jsonl"
        _write_golden(golden)
        assert eval_clustering.main([str(golden), "--resamples", "20", *flags]) == 0
        return capsys.readouterr().out

    def test_the_weight_defaults_to_the_analysts_live_setting(self, tmp_path, capsys, monkeypatch):
        from anveshak.analyst.settings import settings

        monkeypatch.setattr(settings, "entity_blend_weight", 0.25)

        output = self._main(tmp_path, capsys)

        assert "entity blend weight: 0.25" in output
        assert "entity fingerprints: NER fake-ner" in output
        assert "baseline" not in output

    def test_weight_zero_is_cosine_only(self, tmp_path, capsys):
        output = self._main(tmp_path, capsys, "--entity-blend-weight", "0")

        assert "entity blend weight: 0.0" in output
        assert "entity fingerprints: none, cosine only" in output

    def test_a_baseline_weight_alone_compares_the_blend_against_cosine(self, tmp_path, capsys):
        from anveshak.analyst.settings import settings

        output = self._main(tmp_path, capsys, "--baseline-entity-blend-weight", "0")

        assert f"entity blend weight: {settings.entity_blend_weight}" in output
        assert "baseline entity blend weight: 0.0" in output
        assert "baseline live threshold 0.550" in output

    def test_a_baseline_flag_left_out_takes_the_live_weight(self, tmp_path, capsys):
        from anveshak.analyst.settings import settings

        output = self._main(tmp_path, capsys, "--entity-blend-weight", "0", "--baseline-model", "m")

        assert "entity blend weight: 0.0" in output
        assert f"baseline entity blend weight: {settings.entity_blend_weight}" in output

    @pytest.mark.parametrize("weight", ["-0.1", "1.5"])
    def test_a_weight_outside_zero_to_one_is_refused(self, tmp_path, capsys, weight):
        with pytest.raises(SystemExit):
            self._main(tmp_path, capsys, "--entity-blend-weight", weight)
