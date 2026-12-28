"""An identifier cluster's counts cover every item it holds, not the latest batch.

Each identifier cluster cycle only reads identifiers not yet in a cluster. The
upsert used to overwrite source_count and content_item_count with that batch's
counts, so a cluster seen in two sources yesterday and one more today dropped to
one source, fell under the Topic's threshold and stopped signalling. The counts
are now recomputed from identifier_cluster_items after the batch's items land.

Requires: make up (anveshak_test DB migrated).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from tests.conftest import TEST_LABELS, insert_content_item

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

PHONE = "9123456780"

SQL_INSERT_ENTITY = """
    INSERT INTO extracted_entities
        (id, content_item_id, entity_type, entity_text, confidence, language, created_at, labels)
    VALUES ($1, $2, 'PHONE_IN', $3, 0.95, 'en', $4, $5)
"""

SQL_CLUSTER = """
    SELECT source_count, content_item_count
    FROM identifier_clusters
    WHERE topic_id = $1 AND identifier_type = 'PHONE_IN' AND identifier_value = $2
"""


async def _item_with_phone(db_pool, topic_id: str, source_id: str) -> None:
    # Embedded, so the identifier gate admits it as an item clustering reads.
    item_id = await insert_content_item(
        db_pool,
        topic_id,
        source_id,
        f"Call {PHONE} for guaranteed returns {uuid.uuid4()}",
        embedding=[1.0] + [0.0] * 383,
    )
    async with db_pool.acquire() as conn:
        await conn.execute(
            SQL_INSERT_ENTITY, str(uuid.uuid4()), item_id, PHONE, datetime.now(UTC), TEST_LABELS
        )


async def test_cluster_counts_grow_across_cycles(db_pool, make_topic, make_source):
    from anveshak.analyst.scheduler import _run_identifier_cluster_cycle

    topic_id = await make_topic(name="Identifier growth topic")
    sources = [await make_source(name=f"Growth source {n}") for n in range(3)]

    await _item_with_phone(db_pool, topic_id, sources[0])
    await _item_with_phone(db_pool, topic_id, sources[1])
    await _run_identifier_cluster_cycle(db_pool)

    async with db_pool.acquire() as conn:
        first = await conn.fetchrow(SQL_CLUSTER, topic_id, PHONE)
    assert (first["source_count"], first["content_item_count"]) == (2, 2)

    await _item_with_phone(db_pool, topic_id, sources[2])
    await _run_identifier_cluster_cycle(db_pool)

    async with db_pool.acquire() as conn:
        second = await conn.fetchrow(SQL_CLUSTER, topic_id, PHONE)
    assert (second["source_count"], second["content_item_count"]) == (3, 3)
