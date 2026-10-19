"""Situation Binding rules, without a database - issues #60, #61.

The pass itself is exercised end to end in
tests/integration/test_situation_binding_pipeline.py. These pin the pure
decisions it rests on: what a pair scores, which group continues which
Situation, and which pairs are reported as declined.
"""

from __future__ import annotations

import pytest
from anveshak.analyst.situations import (
    BoundGroup,
    Filing,
    PairScore,
    assign_situations,
    declined_pairs,
    group_clusters,
    score_pairs,
)

pytestmark = pytest.mark.unit

WEIGHTS = {"UPI": 1.0, "PHONE_IN": 1.0, "URL_DOMAIN": 0.2}
THRESHOLD = 1.0


def _group(*cluster_ids: str) -> BoundGroup:
    return BoundGroup(cluster_ids=cluster_ids, binding_scores={c: None for c in cluster_ids})


class TestScorePairs:
    def test_a_pair_reports_the_types_it_shares(self):
        scores = score_pairs(
            {
                "a": {("UPI", "x@okaxis"), ("URL_DOMAIN", "thehindu.com")},
                "b": {("UPI", "x@okaxis"), ("URL_DOMAIN", "thehindu.com")},
            },
            WEIGHTS,
        )

        assert scores == {("a", "b"): PairScore(score=1.2, shared_types=("UPI", "URL_DOMAIN"))}

    def test_a_type_counts_once_however_many_values_are_shared(self):
        scores = score_pairs(
            {
                "a": {("URL_DOMAIN", "thehindu.com"), ("URL_DOMAIN", "ndtv.com")},
                "b": {("URL_DOMAIN", "thehindu.com"), ("URL_DOMAIN", "ndtv.com")},
            },
            WEIGHTS,
        )

        assert scores[("a", "b")].score == pytest.approx(0.2)


class TestAssignSituations:
    def test_the_larger_part_of_a_divided_situation_keeps_its_id(self):
        """The smaller part comes first in group order, yet does not take it."""
        membership = {"a": "s1", "b": "s1", "c": "s1"}

        filings = assign_situations([_group("a"), _group("b", "c")], membership)

        assert filings == [Filing(None, ("a",)), Filing("s1", ("b", "c"))]

    def test_a_tie_goes_to_the_earlier_group(self):
        membership = {"a": "s1", "b": "s1"}

        filings = assign_situations([_group("a"), _group("b")], membership)

        assert filings == [Filing("s1", ("a",)), Filing(None, ("b",))]

    def test_two_situations_in_one_group_stay_separate(self):
        """Merging whole Situations is not designed (ADR 0008)."""
        membership = {"a": "s1", "b": "s2"}

        filings = assign_situations([_group("a", "b")], membership)

        assert filings == [Filing("s1", ("a",)), Filing("s2", ("b",))]

    def test_a_departing_cluster_joins_the_situation_leading_its_new_group(self):
        membership = {"a": "s1", "b": "s1", "c": "s1", "d": "s1", "e": "s2"}

        filings = assign_situations([_group("a", "b", "c"), _group("d", "e")], membership)

        assert filings == [Filing("s1", ("a", "b", "c")), Filing("s2", ("d", "e"))]

    def test_joiners_go_to_the_largest_situation_in_the_group(self):
        membership = {"a": "s1", "b": "s2", "c": "s2"}

        filings = assign_situations([_group("a", "b", "c", "x")], membership)

        assert filings == [Filing("s2", ("b", "c", "x")), Filing("s1", ("a",))]

    def test_unfiled_clusters_start_a_new_situation(self):
        assert assign_situations([_group("a")], {}) == [Filing(None, ("a",))]


class TestDeclinedPairs:
    def test_a_pair_below_threshold_in_different_groups_is_declined(self):
        scores = {("a", "b"): PairScore(score=0.2, shared_types=("URL_DOMAIN",))}
        groups = group_clusters(["a", "b"], scores, THRESHOLD)

        assert declined_pairs(scores, groups, THRESHOLD) == [(("a", "b"), scores[("a", "b")])]

    def test_a_pair_joined_through_a_third_cluster_is_not_declined(self):
        scores = {
            ("a", "b"): PairScore(score=1.0, shared_types=("UPI",)),
            ("b", "c"): PairScore(score=1.0, shared_types=("PHONE_IN",)),
            ("a", "c"): PairScore(score=0.2, shared_types=("URL_DOMAIN",)),
        }
        groups = group_clusters(["a", "b", "c"], scores, THRESHOLD)

        assert declined_pairs(scores, groups, THRESHOLD) == []

    def test_a_pair_at_threshold_is_not_declined(self):
        scores = {("a", "b"): PairScore(score=THRESHOLD, shared_types=("UPI",))}
        groups = group_clusters(["a", "b"], scores, THRESHOLD)

        assert declined_pairs(scores, groups, THRESHOLD) == []
