"""An item with no entities has no entity fingerprint.

Every empty set has the same MinHash, so before this two items with no
entities scored Jaccard 1.0 and the entity side of the clustering blend pulled
them together.

pytest.mark.unit: pure functions.
"""

from __future__ import annotations

import pytest
from anveshak.analyst.entity_minhash import compute_entity_minhash, minhash_similarity_matrix

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("texts", [[], [""], ["  ", "\t"]])
def test_no_entity_text_has_no_fingerprint(texts):
    assert compute_entity_minhash(texts) is None


def test_entities_still_fingerprint():
    signature = compute_entity_minhash(["AIIMS", "Delhi"], num_perm=64)
    assert signature is not None and len(signature) == 64
    assert signature == compute_entity_minhash([" aiims ", "DELHI"], num_perm=64)


def test_two_entity_less_items_are_not_boosted():
    matrix = minhash_similarity_matrix(
        [compute_entity_minhash([]), compute_entity_minhash([]), compute_entity_minhash(["X"])]
    )
    assert matrix[0, 1] == 0.0
    assert matrix[0, 2] == 0.0
    assert matrix[2, 2] == 1.0
