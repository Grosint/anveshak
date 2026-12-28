"""The analyst trusts the stored quality verdict (ADR 0011).

Through the real analyse_content job against the test database. The text in
these rows passes every quality rule, so only the stored verdict can be what
stops the job: before ADR 0011 the analyst judged the text again and never
read content_quality, and 578 low_quality items were embedded.
"""

from __future__ import annotations

import uuid

import pytest
from structlog.testing import capture_logs

from tests.conftest import insert_content_item

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

ARTICLE = (
    "The coastal guard intercepted a trawler carrying contraband near the harbour "
    "mouth on Tuesday, and officials said three crew members were detained for "
    "questioning while the cargo was inventoried at the port."
)


async def _low_quality_item(db_pool, make_topic, make_source) -> str:
    topic_id = await make_topic(name=f"Test Topic trusts verdict {uuid.uuid4().hex[:6]}")
    source_id = await make_source()
    return await insert_content_item(
        db_pool,
        topic_id,
        source_id,
        ARTICLE + f" Ref {uuid.uuid4().hex}.",
        content_quality="low_quality",
        quality_gate="paywall",
    )


async def test_low_quality_row_gets_no_embedding_and_no_entities(db_pool, make_topic, make_source):
    from anveshak.analyst.jobs import analyse_content
    from anveshak.analyst.metrics import analyst_content_skipped_quality_total

    item = await _low_quality_item(db_pool, make_topic, make_source)
    before = analyst_content_skipped_quality_total.labels(gate="paywall")._value.get()

    with capture_logs() as logs:
        await analyse_content({"db_pool": db_pool}, item)

    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT embedding, translated_text, topic_relevance_score, entity_minhash "
            "FROM content_items WHERE id = $1",
            item,
        )
        entities = await conn.fetchval(
            "SELECT COUNT(*) FROM extracted_entities WHERE content_item_id = $1", item
        )
    assert dict(row) == {
        "embedding": None,
        "translated_text": None,
        "topic_relevance_score": None,
        "entity_minhash": None,
    }
    assert entities == 0
    skipped = [e for e in logs if e["event"] == "analyst.content_skipped_quality"]
    assert skipped and skipped[0]["gate"] == "paywall"
    after = analyst_content_skipped_quality_total.labels(gate="paywall")._value.get()
    assert after == before + 1


async def test_orphan_sweep_does_not_pick_up_low_quality_rows(db_pool, make_topic, make_source):
    """Otherwise a skipped item is re-enqueued every sweep for an hour."""
    from anveshak.analyst.scheduler import SQL_ORPHANED_CONTENT

    low = await _low_quality_item(db_pool, make_topic, make_source)
    topic_id = await make_topic(name=f"Test Topic trusts verdict {uuid.uuid4().hex[:6]}")
    good = await insert_content_item(
        db_pool, topic_id, await make_source(), ARTICLE + f" Ref {uuid.uuid4().hex}."
    )

    async with db_pool.acquire() as conn:
        # The sweep takes the oldest hundred; date these two first.
        await conn.execute(
            "UPDATE content_items SET captured_at = NOW() - INTERVAL '50 minutes' "
            "WHERE id = ANY($1::text[])",
            [low, good],
        )
        orphans = {r["id"] for r in await conn.fetch(SQL_ORPHANED_CONTENT)}

    assert good in orphans
    assert low not in orphans
