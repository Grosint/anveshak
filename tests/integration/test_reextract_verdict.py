"""scripts/reextract_content.py stores its verdicts through apply_verdict (ADR 0011).

Re-extraction once marked rows low_quality with a bare UPDATE and left their
extracted entities behind. Against the real test database, so the entities
and the enqueue are what is checked.
"""

from __future__ import annotations

import importlib.util
import sys
import uuid
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from anveshak.quality import OVERRIDE_RULESET
from anveshak.scraper.derive import derive_content

from tests.conftest import TEST_LABELS, insert_content_item

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

BODY = (
    "Police probe into the Kaziranga collision that led to the death of 26 people has "
    "revealed that the owner of the minibus had removed a mandatory speed-limiting device."
)


def _script():
    path = Path(__file__).resolve().parents[2] / "scripts" / "reextract_content.py"
    spec = importlib.util.spec_from_file_location("reextract_content", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["reextract_content"] = module
    spec.loader.exec_module(module)
    return module


def _page_labels(rx, extension=None, body_format=None) -> dict[str, str]:
    """The labels a body fetched from the page gives the rewritten row."""
    return rx._Body(
        text=None, title=None, body_extension=extension, body_format=body_format
    ).labels()


async def _item_with_entity(db_pool, make_topic, make_source, text: str) -> str:
    topic_id = await make_topic(name=f"Test Topic reextract {uuid.uuid4().hex[:6]}")
    item = await insert_content_item(
        db_pool, topic_id, await make_source(), text, embedding=[1.0] + [0.0] * 383
    )
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO extracted_entities (id, content_item_id, entity_type, entity_text, labels)"
            " VALUES ($1, $2, 'ORG', 'Clutter Menu', $3::jsonb)",
            str(uuid.uuid4()),
            item,
            TEST_LABELS,
        )
    return item


async def test_replacement_stores_the_new_verdict_and_enqueues(db_pool, make_topic, make_source):
    rx = _script()
    item = await _item_with_entity(db_pool, make_topic, make_source, f"old page {uuid.uuid4()}")
    derived = derive_content(f"{BODY} {uuid.uuid4().hex}")
    arq = AsyncMock()

    assert (
        await rx._write_replacement(db_pool, item, derived, arq, labels=_page_labels(rx))
        == rx.REPLACED
    )

    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT content_quality, quality_gate, quality_ruleset, embedding, labels "
            "FROM content_items WHERE id = $1",
            item,
        )
        entities = await conn.fetchval(
            "SELECT COUNT(*) FROM extracted_entities WHERE content_item_id = $1", item
        )
    assert (row["content_quality"], row["quality_gate"], row["quality_ruleset"]) == (
        derived.verdict.quality,
        derived.verdict.gate,
        derived.verdict.ruleset,
    )
    assert row["embedding"] is None
    assert entities == 0
    arq.enqueue_job.assert_awaited_once()
    # The new body is the fetched page, and the RSS skip (ADR 0013) reads that
    # from the labels. The labels the row already carried are kept.
    assert row["labels"]["body_source"] == "page"
    assert row["labels"]["classification"] == TEST_LABELS["classification"]


async def test_replacement_records_and_clears_a_jsonld_extension(db_pool, make_topic, make_source):
    """body_extension describes the body it was stored with, never an older one."""
    rx = _script()
    item = await _item_with_entity(db_pool, make_topic, make_source, f"old page {uuid.uuid4()}")

    extended = derive_content(f"{BODY} {uuid.uuid4().hex}")
    assert (
        await rx._write_replacement(
            db_pool, item, extended, AsyncMock(), labels=_page_labels(rx, "jsonld_free")
        )
        == rx.REPLACED
    )
    async with db_pool.acquire() as conn:
        labels = await conn.fetchval("SELECT labels FROM content_items WHERE id = $1", item)
    assert labels["body_extension"] == "jsonld_free"

    as_rendered = derive_content(f"{BODY} {uuid.uuid4().hex}")
    assert (
        await rx._write_replacement(
            db_pool, item, as_rendered, AsyncMock(), labels=_page_labels(rx)
        )
        == rx.REPLACED
    )
    async with db_pool.acquire() as conn:
        labels = await conn.fetchval("SELECT labels FROM content_items WHERE id = $1", item)
    assert "body_extension" not in labels
    assert labels["body_source"] == "page"
    assert labels["classification"] == TEST_LABELS["classification"]


async def test_replacement_records_and_clears_the_pdf_format(db_pool, make_topic, make_source):
    """body_format describes the body it was stored with, never an older one."""
    rx = _script()
    item = await _item_with_entity(db_pool, make_topic, make_source, f"old page {uuid.uuid4()}")

    from_pdf = derive_content(f"{BODY} {uuid.uuid4().hex}")
    assert (
        await rx._write_replacement(
            db_pool, item, from_pdf, AsyncMock(), labels=_page_labels(rx, body_format="pdf")
        )
        == rx.REPLACED
    )
    async with db_pool.acquire() as conn:
        labels = await conn.fetchval("SELECT labels FROM content_items WHERE id = $1", item)
    assert labels["body_format"] == "pdf"

    from_page = derive_content(f"{BODY} {uuid.uuid4().hex}")
    assert (
        await rx._write_replacement(db_pool, item, from_page, AsyncMock(), labels=_page_labels(rx))
        == rx.REPLACED
    )
    async with db_pool.acquire() as conn:
        labels = await conn.fetchval("SELECT labels FROM content_items WHERE id = $1", item)
    assert "body_format" not in labels
    assert labels["classification"] == TEST_LABELS["classification"]


async def test_duplicate_is_an_override_that_clears_derived_data(db_pool, make_topic, make_source):
    rx = _script()
    text = f"{BODY} {uuid.uuid4().hex}"
    derived = derive_content(text)
    topic_id = await make_topic(name=f"Test Topic reextract {uuid.uuid4().hex[:6]}")
    # Another row already holds the hash the new text produces.
    await insert_content_item(
        db_pool, topic_id, await make_source(), text, content_hash=derived.content_hash
    )
    item = await _item_with_entity(db_pool, make_topic, make_source, f"old page {uuid.uuid4()}")

    assert (
        await rx._write_replacement(db_pool, item, derived, AsyncMock(), labels=_page_labels(rx))
        == rx.DUPLICATE
    )

    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT content_quality, quality_gate, quality_ruleset, embedding "
            "FROM content_items WHERE id = $1",
            item,
        )
        entities = await conn.fetchval(
            "SELECT COUNT(*) FROM extracted_entities WHERE content_item_id = $1", item
        )
    assert (row["content_quality"], row["quality_gate"], row["quality_ruleset"]) == (
        "low_quality",
        "duplicate",
        OVERRIDE_RULESET,
    )
    assert row["embedding"] is None
    assert entities == 0
