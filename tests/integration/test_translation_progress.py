"""Chunked translation against the real test database (migration 005).

What the unit tests cannot show: that the gated queries really skip a pending
item and pick it up once complete, that the compare-and-set really stops a
duplicate chunk from inserting its entities twice, and that a verdict
downgrade really stops a queued chunk.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import asyncpg
import pytest
from anveshak.analyst.translation import TranslationResult
from anveshak.quality import QualityVerdict, current_ruleset
from anveshak.quality_db import apply_verdict

from tests.conftest import TEST_LABELS, insert_content_item

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_REPO = Path(__file__).resolve().parents[2]
TEXT = "पहला वाक्य यहाँ है. " * 200


def _embedding() -> list[float]:
    return [1.0] + [0.0] * 383


async def _pending_item(db_pool, make_topic, make_source, offset: int = 1500) -> tuple[str, str]:
    topic_id = await make_topic(name=f"Test Topic chunks {uuid.uuid4().hex[:6]}")
    source_id = await make_source()
    item = await insert_content_item(
        db_pool, topic_id, source_id, TEXT, embedding=_embedding(), language="hi"
    )
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE content_items SET translated_text = 'EN head', translation_model = 'm', "
            "translation_pending_from = $2, translation_pending_since = NOW() WHERE id = $1",
            item,
            offset,
        )
    return item, topic_id


async def _complete(db_pool, item: str) -> None:
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE content_items SET translation_pending_from = NULL, "
            "translation_pending_since = NULL WHERE id = $1",
            item,
        )


async def _gated_reads(db_pool, topic_id: str) -> dict[str, set[str]]:
    from anveshak.analyst import clustering, scheduler
    from anveshak.reporter import db as reporter_db

    now = datetime.now(UTC)
    vector = "[" + ",".join(str(x) for x in _embedding()) + "]"
    async with db_pool.acquire() as conn:
        reads = {
            "SQL_TOPIC_EMBEDDINGS": await conn.fetch(
                clustering.SQL_TOPIC_EMBEDDINGS, topic_id, 0.0
            ),
            "SQL_TOPIC_EMBEDDINGS_WINDOWED": await conn.fetch(
                clustering.SQL_TOPIC_EMBEDDINGS_WINDOWED, topic_id, 0.0, 30, now
            ),
            "SQL_UNCLUSTERED_EMBEDDINGS": await conn.fetch(
                clustering.SQL_UNCLUSTERED_EMBEDDINGS, topic_id, 0.0
            ),
            "SQL_UNCLUSTERED_EMBEDDINGS_WINDOWED": await conn.fetch(
                clustering.SQL_UNCLUSTERED_EMBEDDINGS_WINDOWED, topic_id, 0.0, 30, now
            ),
            "SQL_FETCH_RAG_CHUNKS": await conn.fetch(
                reporter_db.SQL_FETCH_RAG_CHUNKS, topic_id, 0.0, vector, 10, 0.0
            ),
        }
        topics = await conn.fetch(scheduler.SQL_ACTIVE_TOPICS_PRIORITIZED)
    found = {
        name: {r["content_item_id"] if "content_item_id" in r else r["id"] for r in rows}
        for name, rows in reads.items()
    }
    found["SQL_ACTIVE_TOPICS_PRIORITIZED"] = {r["id"] for r in topics}
    return found


async def test_pending_item_is_read_only_once_complete(db_pool, make_topic, make_source):
    item, topic_id = await _pending_item(db_pool, make_topic, make_source)

    pending = await _gated_reads(db_pool, topic_id)
    for name, ids in pending.items():
        assert item not in ids and topic_id not in ids, f"{name} read a pending item"

    await _complete(db_pool, item)
    complete = await _gated_reads(db_pool, topic_id)
    for name, ids in complete.items():
        assert item in ids or topic_id in ids, f"{name} missed a complete item"


async def test_negative_offset_is_refused(db_pool, make_topic, make_source):
    item, _ = await _pending_item(db_pool, make_topic, make_source)
    async with db_pool.acquire() as conn:
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(
                "UPDATE content_items SET translation_pending_from = -1 WHERE id = $1", item
            )


class _Entity:
    def __init__(self, entity_type: str, entity_text: str) -> None:
        self.entity_type = entity_type
        self.entity_text = entity_text
        self.confidence = 0.9
        self.language = "en"


async def _run_chunk(db_pool, item: str, offset: int, translation: TranslationResult) -> AsyncMock:
    from anveshak.analyst import jobs

    enqueue = AsyncMock()
    with (
        patch.object(jobs, "translate_to_english", return_value=translation),
        patch.object(jobs, "is_model_loaded", return_value=True),
        patch.object(jobs, "parse_entities", return_value=[_Entity("PERSON", "Rao")]),
        patch.object(jobs, "geocode_and_store", new=AsyncMock(return_value=0)),
        patch.object(jobs, "enqueue_translate_chunk", new=enqueue),
    ):
        await jobs.translate_chunk({"db_pool": db_pool, "redis": AsyncMock()}, item, offset)
    return enqueue


async def _entity_count(db_pool, item: str) -> int:
    async with db_pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT COUNT(*) FROM extracted_entities WHERE content_item_id = $1", item
        )


async def test_chunk_appends_and_a_duplicate_run_inserts_nothing(db_pool, make_topic, make_source):
    item, _ = await _pending_item(db_pool, make_topic, make_source)

    enqueue = await _run_chunk(db_pool, item, 1500, TranslationResult("EN second", 1500))
    duplicate = await _run_chunk(db_pool, item, 1500, TranslationResult("EN second", 1500))

    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT translated_text, translation_pending_from FROM content_items WHERE id = $1",
            item,
        )
    assert row["translated_text"] == "EN head\nEN second"
    assert row["translation_pending_from"] == 3000
    assert await _entity_count(db_pool, item) == 1
    enqueue.assert_awaited_once()
    duplicate.assert_not_awaited()


async def test_last_chunk_completes_and_fingerprints_the_item(db_pool, make_topic, make_source):
    from anveshak.analyst.entity_minhash import compute_entity_minhash

    item, _ = await _pending_item(db_pool, make_topic, make_source)
    async with db_pool.acquire() as conn:
        for entity_type, text in (("GPE", "Delhi"), ("PHONE_IN", "9876543210")):
            await conn.execute(
                "INSERT INTO extracted_entities (id, content_item_id, entity_type, entity_text, "
                "labels) VALUES ($1, $2, $3, $4, $5::jsonb)",
                str(uuid.uuid4()),
                item,
                entity_type,
                text,
                TEST_LABELS,
            )

    await _run_chunk(db_pool, item, 1500, TranslationResult("EN last", len(TEXT) - 1500))

    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT translation_pending_from, translation_pending_since, entity_minhash "
            "FROM content_items WHERE id = $1",
            item,
        )
    assert row["translation_pending_from"] is None
    assert row["translation_pending_since"] is None
    # NER entities only: the identifier stored beside them is left out.
    assert list(row["entity_minhash"]) == compute_entity_minhash(["Delhi", "Rao"])


async def test_downgrade_stops_a_queued_chunk(db_pool, make_topic, make_source):
    item, _ = await _pending_item(db_pool, make_topic, make_source)
    low = QualityVerdict(quality="low_quality", gate="unique_ratio", ruleset=current_ruleset())
    async with db_pool.acquire() as conn:
        await apply_verdict(conn, item, low, arq_pool=None)
        row = await conn.fetchrow(
            "SELECT translation_pending_from, translation_pending_since FROM content_items "
            "WHERE id = $1",
            item,
        )
    assert row["translation_pending_from"] is None
    assert row["translation_pending_since"] is None

    enqueue = await _run_chunk(db_pool, item, 1500, TranslationResult("EN second", 1500))

    assert await _entity_count(db_pool, item) == 0
    enqueue.assert_not_awaited()


async def test_sweep_gives_up_on_an_old_pending_item(db_pool, make_topic, make_source):
    from anveshak.analyst import scheduler

    item, _ = await _pending_item(db_pool, make_topic, make_source)
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE content_items SET translation_pending_since = NOW() - INTERVAL '30 days' "
            "WHERE id = $1",
            item,
        )

    await scheduler.sweep_stalled_translations(db_pool, AsyncMock())

    async with db_pool.acquire() as conn:
        pending = await conn.fetchval(
            "SELECT translation_pending_from FROM content_items WHERE id = $1", item
        )
    assert pending is None


# ---------------------------------------------------------------------------
# The one-off scripts
# ---------------------------------------------------------------------------


def _script(name: str):
    spec = importlib.util.spec_from_file_location(name, _REPO / "scripts" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


async def test_bundled_live_items_are_found_and_deleted_children_first(
    db_pool, make_topic, make_source, tmp_path
):
    script = _script("delete_bundled_live_items")
    topic_id = await make_topic(name=f"Test Topic live {uuid.uuid4().hex[:6]}")
    source_id = await make_source(platform="rss")
    tag = uuid.uuid4().hex[:8]
    cluster_id = f"cluster-{uuid.uuid4()}"
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO narrative_clusters (id, topic_id, label, item_count, labels) "
            "VALUES ($1, $2, 'c', 2, $3::jsonb)",
            cluster_id,
            topic_id,
            TEST_LABELS,
        )
    bundle = await insert_content_item(
        db_pool,
        topic_id,
        source_id,
        f"bundle {tag}",
        url=f"https://www.bbc.co.uk/hindi/live/{tag}",
        embedding=_embedding(),
        cluster_id=cluster_id,
    )
    post = await insert_content_item(
        db_pool,
        topic_id,
        source_id,
        f"post {tag}",
        url=f"https://www.bbc.com/hindi/live/{tag}#post-asset:{tag}",
        embedding=_embedding(),
        cluster_id=cluster_id,
    )
    article = await insert_content_item(
        db_pool,
        topic_id,
        source_id,
        f"article {tag}",
        url=f"https://www.bbc.co.uk/hindi/articles/{tag}?ref=/live/",
    )
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO extracted_entities (id, content_item_id, entity_type, entity_text, "
            "labels) VALUES ($1, $2, 'GPE', 'Delhi', $3::jsonb)",
            str(uuid.uuid4()),
            bundle,
            TEST_LABELS,
        )
        plan = await script.plan_deletion(conn)
        ours = [b for b in plan.bundles if tag in b.url]
        assert [b.id for b in ours] == [bundle]
        assert plan.dependents["extracted_entities"] >= 1

        only_ours = script.Plan(bundles=tuple(ours), dependents={}, reports=())
        archive = await script.archive_bundles(conn, only_ours, tmp_path)
        assert await script.delete_bundles(conn, only_ours) == 1

        remaining = {
            r["id"]
            for r in await conn.fetch(
                "SELECT id FROM content_items WHERE id = ANY($1::text[])", [bundle, post, article]
            )
        }
        orphans = await conn.fetchval(
            "SELECT COUNT(*) FROM extracted_entities WHERE content_item_id = $1", bundle
        )
        count = await conn.fetchval(
            "SELECT item_count FROM narrative_clusters WHERE id = $1", cluster_id
        )
    assert remaining == {post, article}
    assert orphans == 0
    assert count == 1
    (line,) = archive.read_text(encoding="utf-8").splitlines()
    archived = json.loads(line)
    assert archived["item"]["id"] == bundle
    assert "embedding" not in archived["item"]
    assert [e["entity_text"] for e in archived["entities"]] == ["Delhi"]


async def test_retranslate_resets_and_enqueues(db_pool, make_topic, make_source):
    script = _script("retranslate_items")
    item, _ = await _pending_item(db_pool, make_topic, make_source)
    arq = AsyncMock()

    assert await script.retranslate(db_pool, arq, [item]) == (1, 1)

    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT embedding, translated_text, translation_pending_from, content_quality "
            "FROM content_items WHERE id = $1",
            item,
        )
    assert row["embedding"] is None
    assert row["translated_text"] is None
    assert row["translation_pending_from"] is None
    assert row["content_quality"] == "good"
    arq.enqueue_job.assert_awaited_once()
