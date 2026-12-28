"""Relevance calibration against the real schema.

The cutoff calibration stores must follow the topic's own background of
scores, and low_quality items (ADR 0011) must not be part of that background.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable

import asyncpg
import numpy as np
import pytest
from anveshak.analyst.relevance import calibrate_topic_thresholds

from tests.conftest import insert_content_item

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def _embedding() -> list[float]:
    return [1.0] + [0.0] * 383


async def _seed(
    db_pool: asyncpg.Pool,
    topic_id: str,
    source_id: str,
    scores: Iterable[float],
    **quality: str,
) -> None:
    for score in scores:
        item_id = await insert_content_item(
            db_pool,
            topic_id,
            source_id,
            f"Calibration item {uuid.uuid4()}",
            embedding=_embedding(),
            **quality,
        )
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE content_items SET topic_relevance_score = $1 WHERE id = $2",
                float(score),
                item_id,
            )


async def _stored_cutoff(db_pool: asyncpg.Pool, topic_id: str) -> float | None:
    async with db_pool.acquire() as conn:
        value = await conn.fetchval(
            "SELECT topic_relevance_threshold FROM topics WHERE id = $1", topic_id
        )
    return float(value) if value is not None else None


async def test_narrow_topic_keeps_the_default(db_pool, make_topic, make_source):
    topic_id = await make_topic(name=f"Test Topic narrow {uuid.uuid4().hex[:6]}")
    source_id = await make_source()
    rng = np.random.default_rng(7)
    await _seed(db_pool, topic_id, source_id, list(rng.normal(0.19, 0.07, 160)) + [0.42, 0.46])

    await calibrate_topic_thresholds(db_pool)

    # The column is a real, so compare at its precision.
    assert await _stored_cutoff(db_pool, topic_id) == pytest.approx(0.35, abs=1e-6)


async def test_low_quality_items_are_left_out_of_the_background(db_pool, make_topic, make_source):
    """Twenty-five good items with a low, tight background give a low cutoff. Fifty
    low_quality items at a high score would lift the background to the default
    if they were counted."""
    topic_id = await make_topic(name=f"Test Topic quality {uuid.uuid4().hex[:6]}")
    source_id = await make_source()
    rng = np.random.default_rng(3)
    await _seed(db_pool, topic_id, source_id, rng.normal(0.12, 0.02, 25))
    await _seed(
        db_pool,
        topic_id,
        source_id,
        rng.normal(0.6, 0.02, 50),
        content_quality="low_quality",
        quality_gate="nav_icon",
    )

    await calibrate_topic_thresholds(db_pool)

    cutoff = await _stored_cutoff(db_pool, topic_id)
    assert cutoff is not None
    assert 0.15 < cutoff < 0.22


async def test_topic_with_too_few_items_keeps_no_cutoff(db_pool, make_topic, make_source):
    topic_id = await make_topic(name=f"Test Topic few {uuid.uuid4().hex[:6]}")
    source_id = await make_source()
    await _seed(db_pool, topic_id, source_id, [0.1, 0.2, 0.3])

    await calibrate_topic_thresholds(db_pool)

    assert await _stored_cutoff(db_pool, topic_id) is None
