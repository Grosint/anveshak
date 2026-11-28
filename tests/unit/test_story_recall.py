"""Story recall scoring - issue #97.

Story recall asks the question an analyst asks of clustering: did a story that
several independent Sources reported end up in one Narrative Cluster. These pin
the scoring rules on corpus items and their final placements, so they run
without Docker. tests/integration/test_replay_driver.py covers the same metric
read off a real Replay.
"""

from __future__ import annotations

import hashlib

import pytest

from scripts.import_corpus import CorpusItem, CorpusSource
from scripts.story_recall import (
    Placement,
    StoryRecall,
    StoryRecallError,
    corpus_content_hash,
    score_stories,
    story_recall_lines,
    verify_must_pass,
)

pytestmark = pytest.mark.unit


def _source(letter: str, platform: str = "web") -> CorpusSource:
    return CorpusSource(
        handle=f"https://outlet-{letter}.example/feed", name=f"Outlet {letter}", platform=platform
    )


def _item(text: str, letter: str, story_id: str | None, platform: str = "web") -> CorpusItem:
    return CorpusItem(
        url=f"https://outlet-{letter}.example/{hashlib.sha256(text.encode()).hexdigest()[:12]}",
        text=text,
        source=_source(letter, platform),
        story_id=story_id,
    )


def _placed(item: CorpusItem, cluster: str | None, source_id: str | None = None) -> tuple:
    """A content row for the item, as the end of a Replay leaves it."""
    source = source_id or f"source-{item.source.handle}"
    return corpus_content_hash(item), Placement(source_id=source, cluster_id=cluster)


def _score(items, placements, must_pass=()):
    return score_stories(items, dict(placements), must_pass=must_pass)


class TestAStoryPasses:
    def test_when_two_of_its_sources_share_a_cluster(self) -> None:
        a = _item("Minister visits the border post.", "a", "malik-visit")
        b = _item("The minister toured the frontier.", "b", "malik-visit")

        recall = _score([a, b], [_placed(a, "c1"), _placed(b, "c1")])

        assert recall is not None
        assert recall.passed == ("malik-visit",)
        assert recall.failed == ()
        assert recall.recall == 1.0

    def test_when_only_two_of_three_sources_share_a_cluster(self) -> None:
        a = _item("Body one.", "a", "malik-visit")
        b = _item("Body two.", "b", "malik-visit")
        c = _item("Body three.", "c", "malik-visit")

        recall = _score([a, b, c], [_placed(a, "c1"), _placed(b, "c2"), _placed(c, "c2")])

        assert recall is not None
        assert recall.passed == ("malik-visit",)


class TestAStoryFails:
    def test_when_its_sources_land_in_different_clusters(self) -> None:
        a = _item("Body one.", "a", "malik-visit")
        b = _item("Body two.", "b", "malik-visit")

        recall = _score([a, b], [_placed(a, "c1"), _placed(b, "c2")])

        assert recall is not None
        assert recall.failed == ("malik-visit",)
        assert recall.recall == 0.0

    def test_when_two_items_of_one_source_share_a_cluster(self) -> None:
        """Independence counts Sources: one outlet twice is not corroboration."""
        a1 = _item("Body one.", "a", "malik-visit")
        a2 = _item("Body two.", "a", "malik-visit")
        b = _item("Body three.", "b", "malik-visit")

        recall = _score([a1, a2, b], [_placed(a1, "c1"), _placed(a2, "c1"), _placed(b, "c2")])

        assert recall is not None
        assert recall.failed == ("malik-visit",)

    def test_when_its_items_never_clustered(self) -> None:
        a = _item("Body one.", "a", "malik-visit")
        b = _item("Body two.", "b", "malik-visit")

        recall = _score([a, b], [_placed(a, None), _placed(b, None)])

        assert recall is not None
        assert recall.failed == ("malik-visit",)

    def test_when_an_item_never_arrived(self) -> None:
        """A story whose second Source was dropped at ingest is a miss, not exempt."""
        a = _item("Body one.", "a", "malik-visit")
        b = _item("Body two.", "b", "malik-visit")

        recall = _score([a, b], [_placed(a, "c1")])

        assert recall is not None
        assert recall.failed == ("malik-visit",)

    def test_when_one_stored_row_stands_for_two_sources_identical_text(self) -> None:
        """Identical bodies are one row by the dedup rule, carrying one Source."""
        a = _item("Same wire copy.", "a", "malik-visit")
        b = _item("Same wire copy.", "b", "malik-visit")
        assert corpus_content_hash(a) == corpus_content_hash(b)

        recall = _score([a, b], [_placed(a, "c1")])

        assert recall is not None
        assert recall.failed == ("malik-visit",)


class TestWhichStoriesCount:
    def test_a_story_from_one_source_is_left_out_of_recall(self) -> None:
        a1 = _item("Body one.", "a", "local-fire")
        a2 = _item("Body two.", "a", "local-fire")
        b = _item("Body three.", "b", "malik-visit")
        c = _item("Body four.", "c", "malik-visit")

        recall = _score(
            [a1, a2, b, c],
            [_placed(a1, "c1"), _placed(a2, "c1"), _placed(b, "c2"), _placed(c, "c3")],
        )

        assert recall is not None
        assert recall.single_source == ("local-fire",)
        assert recall.passed == ()
        assert recall.failed == ("malik-visit",)
        assert recall.recall == 0.0

    def test_one_handle_on_two_platforms_is_two_sources(self) -> None:
        """A Source is a handle on a platform, the key the ingest path looks it up by."""
        a = _item("Body one.", "a", "malik-visit", platform="web")
        b = _item("Body two.", "a", "malik-visit", platform="telegram")

        recall = _score([a, b], [_placed(a, "c1", "s-web"), _placed(b, "c1", "s-telegram")])

        assert recall is not None
        assert recall.passed == ("malik-visit",)

    def test_recall_is_the_share_of_multi_source_stories_that_passed(self) -> None:
        stories = ("alpha", "bravo", "charlie", "delta")
        items, placements = [], []
        for index, story in enumerate(stories):
            first = _item(f"{story} one.", "a", story)
            second = _item(f"{story} two.", "b", story)
            items += [first, second]
            # alpha, bravo and charlie stay together; delta is split.
            placements += [
                _placed(first, f"k-{story}"),
                _placed(second, f"k-{story}" if index < 3 else "elsewhere"),
            ]

        recall = _score(items, placements)

        assert recall is not None
        assert recall.passed == ("alpha", "bravo", "charlie")
        assert recall.failed == ("delta",)
        assert recall.recall == 0.75

    def test_an_unlabelled_item_belongs_to_no_story(self) -> None:
        a = _item("Body one.", "a", "malik-visit")
        b = _item("Body two.", "b", "malik-visit")
        stray = _item("Unrelated.", "c", None)

        recall = _score([a, b, stray], [_placed(a, "c1"), _placed(b, "c2"), _placed(stray, "c1")])

        assert recall is not None
        assert recall.failed == ("malik-visit",)


class TestAbsentRecall:
    def test_a_corpus_with_no_story_id_has_no_recall(self) -> None:
        a = _item("Body one.", "a", None)
        b = _item("Body two.", "b", None)

        assert _score([a, b], [_placed(a, "c1"), _placed(b, "c1")]) is None

    def test_labels_with_no_multi_source_story_report_no_value_rather_than_zero(self) -> None:
        a1 = _item("Body one.", "a", "local-fire")
        a2 = _item("Body two.", "a", "local-fire")

        recall = _score([a1, a2], [_placed(a1, "c1"), _placed(a2, "c1")])

        assert recall is not None
        assert recall.recall is None
        assert recall.single_source == ("local-fire",)


class TestMustPassStories:
    def _corpus(self) -> tuple[list[CorpusItem], list[tuple]]:
        kept = [_item("Kept one.", "a", "kept"), _item("Kept two.", "b", "kept")]
        split = [_item("Split one.", "a", "malik-visit"), _item("Split two.", "b", "malik-visit")]
        placements = [
            _placed(kept[0], "c1"),
            _placed(kept[1], "c1"),
            _placed(split[0], "c2"),
            _placed(split[1], "c3"),
        ]
        return kept + split, placements

    def test_each_is_reported_by_name_in_the_order_asked(self) -> None:
        items, placements = self._corpus()

        recall = _score(items, placements, must_pass=("malik-visit", "kept"))

        assert recall is not None
        assert recall.must_pass == (("malik-visit", False), ("kept", True))
        assert recall.must_pass_failed == ("malik-visit",)

    def test_none_asked_means_none_failed(self) -> None:
        items, placements = self._corpus()

        recall = _score(items, placements)

        assert recall is not None
        assert recall.must_pass == ()
        assert recall.must_pass_failed == ()


class TestMustPassRefusals:
    """Checked before a Replay resets, so a run cannot spend hours to check nothing."""

    def test_a_story_the_corpus_does_not_label_is_refused(self) -> None:
        items = [_item("Body one.", "a", "kept"), _item("Body two.", "b", "kept")]

        with pytest.raises(StoryRecallError) as exc:
            verify_must_pass(items, ["malik-visit"])

        assert "malik-visit" in str(exc.value)

    def test_a_single_source_story_is_refused(self) -> None:
        """It can never pass, so naming it must-pass is a labelling mistake."""
        items = [_item("Body one.", "a", "malik-visit"), _item("Body two.", "a", "malik-visit")]

        with pytest.raises(StoryRecallError) as exc:
            verify_must_pass(items, ["malik-visit"])

        assert "one Source" in str(exc.value)

    def test_a_multi_source_story_is_accepted(self) -> None:
        items = [_item("Body one.", "a", "malik-visit"), _item("Body two.", "b", "malik-visit")]

        verify_must_pass(items, ["malik-visit"])


class TestRenderedLines:
    """What the Replay prints under its item and Signal counts."""

    def test_a_scored_run_names_every_story_and_each_must_pass(self) -> None:
        recall = StoryRecall(
            passed=("kept",),
            failed=("malik-visit", "split"),
            single_source=("lone",),
            must_pass=(("malik-visit", False), ("kept", True)),
        )

        assert story_recall_lines(recall) == [
            "story recall: 0.33, 1 of 3 multi-Source stories in one Narrative Cluster",
            "  passed: kept",
            "  failed: malik-visit, split",
            "  one Source only, not counted: lone",
            "  must-pass malik-visit: FAILED",
            "  must-pass kept: passed",
        ]

    def test_an_unlabelled_run_says_there_is_no_value(self) -> None:
        assert story_recall_lines(None) == ["story recall: none, no corpus item carries a story_id"]

    def test_labels_with_nothing_to_count_say_so_rather_than_print_zero(self) -> None:
        recall = StoryRecall(passed=(), failed=(), single_source=("lone",))

        assert story_recall_lines(recall) == [
            "story recall: none, no labelled story has two or more Sources",
            "  one Source only, not counted: lone",
        ]
