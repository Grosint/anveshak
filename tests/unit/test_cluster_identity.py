"""A narrative cluster's ID comes from its members, not from a Leiden community index.

The community index restarts at 0 on every Leiden pass, so an ID built from it
let a later pass overwrite an earlier cluster on the same topic. An ID built
from the member set only repeats when the same items form the same cluster
again, which is the case where the upsert should update the row.

pytest.mark.unit - pure function, no DB.
"""

from __future__ import annotations

import uuid

import pytest
from anveshak.analyst.clustering import cluster_id_for_members

pytestmark = pytest.mark.unit

TOPIC = "7c1f2b8e-0d47-4c51-9a3e-5b0f6f0d2a11"
OTHER_TOPIC = "e2a9c3d4-1b5f-4e6a-8c7d-9f0a1b2c3d4e"


def test_the_same_members_in_any_order_give_the_same_id() -> None:
    assert cluster_id_for_members(TOPIC, ["a", "b", "c"]) == cluster_id_for_members(
        TOPIC, ["c", "a", "b"]
    )


def test_different_member_sets_on_one_topic_give_different_ids() -> None:
    assert cluster_id_for_members(TOPIC, ["a", "b"]) != cluster_id_for_members(TOPIC, ["c", "d"])


def test_a_member_set_that_grows_by_one_item_gets_a_different_id() -> None:
    assert cluster_id_for_members(TOPIC, ["a", "b"]) != cluster_id_for_members(
        TOPIC, ["a", "b", "c"]
    )


def test_the_same_members_on_two_topics_give_different_ids() -> None:
    assert cluster_id_for_members(TOPIC, ["a", "b"]) != cluster_id_for_members(
        OTHER_TOPIC, ["a", "b"]
    )


def test_the_id_is_a_uuid() -> None:
    assert uuid.UUID(cluster_id_for_members(TOPIC, ["a", "b"])).version == 5


def test_the_id_never_matches_an_id_from_the_old_community_index_scheme() -> None:
    old_ids = {str(uuid.uuid5(uuid.NAMESPACE_URL, f"{TOPIC}:{n}")) for n in range(50)}
    assert cluster_id_for_members(TOPIC, ["0"]) not in old_ids
