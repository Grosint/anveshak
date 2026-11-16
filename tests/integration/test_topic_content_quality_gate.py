"""The topic content feed says why an item is hidden (ADR 0011).

A low_quality item is left out of the feed by default. With
include_low_quality it is listed, and it carries its verdict and the gate that
decided it, so an analyst can see why it was hidden.
"""

from __future__ import annotations

import uuid

import pytest
from anveshak.api.db.topics import get_topic_content

from tests.conftest import insert_content_item

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

ARTICLE = (
    "The coastal guard intercepted a trawler carrying contraband near the harbour "
    "mouth on Tuesday, and officials said three crew members were detained."
)


async def _feed(db_pool, topic_id: str, include_low_quality: bool) -> dict[str, dict]:
    async with db_pool.acquire() as conn:
        rows = await get_topic_content(
            conn, topic_id, 50, 0, None, None, include_low_quality=include_low_quality
        )
    return {row["id"]: row for row in rows}


async def test_hidden_item_is_listed_with_its_gate_on_request(db_pool, make_topic, make_source):
    topic_id = await make_topic(name=f"Test Topic feed gate {uuid.uuid4().hex[:6]}")
    source_id = await make_source()
    good = await insert_content_item(db_pool, topic_id, source_id, f"{ARTICLE} {uuid.uuid4()}")
    hidden = await insert_content_item(
        db_pool,
        topic_id,
        source_id,
        f"Home News Sports {uuid.uuid4()}",
        content_quality="low_quality",
        quality_gate="nav_icon",
    )

    default = await _feed(db_pool, topic_id, include_low_quality=False)
    assert good in default and hidden not in default
    assert (default[good]["content_quality"], default[good]["quality_gate"]) == ("good", "passed")

    everything = await _feed(db_pool, topic_id, include_low_quality=True)
    assert (everything[hidden]["content_quality"], everything[hidden]["quality_gate"]) == (
        "low_quality",
        "nav_icon",
    )
