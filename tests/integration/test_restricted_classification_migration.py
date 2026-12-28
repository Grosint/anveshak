"""Migration 004: dark-web items and their entities are RESTRICTED again.

The repair SQL runs inside a rolled-back transaction against hand-built rows,
so the test never depends on what the test database holds.

Requires: make up.
"""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path

import pytest

from tests.conftest import TEST_LABELS, TEST_ORG_ID

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_MIGRATION = next(
    (Path(__file__).resolve().parents[2] / "services" / "api" / "migrations" / "versions").glob(
        "004_*.py"
    )
)


def _load_migration():
    spec = importlib.util.spec_from_file_location("migration_004", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


migration = _load_migration()


async def _item(conn, topic_id: str, platform: str) -> tuple[str, str]:
    source_id, item_id = str(uuid.uuid4()), str(uuid.uuid4())
    await conn.execute(
        """INSERT INTO sources (id, name, url_or_handle, platform, credibility_score,
                                org_id, created_at, updated_at, labels)
           VALUES ($1, 'src', $2, $3, 50, $4, NOW(), NOW(), $5)""",
        source_id,
        f"http://{source_id[:8]}.onion",
        platform,
        TEST_ORG_ID,
        TEST_LABELS,
    )
    await conn.execute(
        """INSERT INTO content_items
               (id, topic_id, source_id, raw_text, clean_text, content_hash, url,
                captured_at, credibility_score_at_capture, org_id, labels,
                content_quality, quality_gate, quality_ruleset)
           VALUES ($1, $2, $3, 't', 't', $1, $4, NOW(), 50, $5, $6,
                   'good', 'passed', 'test:fixture')""",
        item_id,
        topic_id,
        source_id,
        f"https://example.com/{item_id}",
        TEST_ORG_ID,
        {**TEST_LABELS, "keywords": ["wallet"]},
    )
    entity_id = str(uuid.uuid4())
    await conn.execute(
        """INSERT INTO extracted_entities
               (id, content_item_id, entity_type, entity_text, confidence, language,
                created_at, labels)
           VALUES ($1, $2, 'CRYPTO_BTC', 'bc1qexample', 0.9, 'en', NOW(), $3)""",
        entity_id,
        item_id,
        TEST_LABELS,
    )
    return item_id, entity_id


async def test_darkweb_item_and_its_entities_become_restricted_again(db_pool, make_topic):
    topic_id = await make_topic(name="Restricted repair topic")
    async with db_pool.acquire() as conn:
        tx = conn.transaction()
        await tx.start()
        try:
            dark_item, dark_entity = await _item(conn, topic_id, "darkweb")
            open_item, open_entity = await _item(conn, topic_id, "rss")

            await conn.execute(migration.SQL_RESTORE_DARKWEB_ITEMS)
            await conn.execute(migration.SQL_ENTITIES_INHERIT_ITEM_CLASSIFICATION)

            labels = {
                key: await conn.fetchval(f"SELECT labels FROM {table} WHERE id = $1", key_id)
                for key, table, key_id in [
                    ("dark_item", "content_items", dark_item),
                    ("dark_entity", "extracted_entities", dark_entity),
                    ("open_item", "content_items", open_item),
                    ("open_entity", "extracted_entities", open_entity),
                ]
            }
        finally:
            await tx.rollback()

    assert labels["dark_item"]["classification"] == "RESTRICTED"
    assert labels["dark_item"]["domain"] == "darkweb"
    assert labels["dark_item"]["keywords"] == ["wallet"], "the analyst's keys are kept"
    assert labels["dark_entity"]["classification"] == "RESTRICTED"
    assert labels["dark_entity"]["domain"] == "darkweb"
    assert labels["open_item"]["classification"] == "OPEN"
    assert labels["open_entity"] == TEST_LABELS
