"""Topic relevance scoring — filter irrelevant content before clustering.

Computes cosine similarity between a content item's embedding and the topic's
query embedding (topic name + keywords). Items below the threshold are excluded
from clustering but remain in the DB for auditability.

Reuses the same pattern as backfill.py — encode topic keywords, dot-product
against content embeddings. Both vectors are L2-normalized by encode_text(),
so cosine similarity = dot product.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

import asyncpg
import numpy as np
import structlog

from .embeddings import encode_text
from .metrics import analyst_topic_threshold
from .settings import settings

log = structlog.get_logger()

# ---------------------------------------------------------------------------
# SQL for auto-calibration
# ---------------------------------------------------------------------------

# Every recent score per topic. Median and MAD are computed in Python. No
# HAVING on the count, so a topic with too few items is logged as skipped
# rather than left out without a word. Low-quality items are not part of the
# topic's background (ADR 0011).
SQL_TOPIC_RELEVANCE_SCORES = """
    SELECT t.id AS topic_id,
           t.name AS topic_name,
           t.topic_relevance_threshold AS current_threshold,
           array_agg(ci.topic_relevance_score) AS scores
    FROM topics t
    JOIN content_items ci ON ci.topic_id = t.id
    WHERE ci.embedding IS NOT NULL
      AND ci.topic_relevance_score IS NOT NULL
      AND ci.content_quality <> 'low_quality'
      AND ci.created_at > NOW() - INTERVAL '7 days'
    GROUP BY t.id, t.name, t.topic_relevance_threshold
"""

SQL_UPDATE_TOPIC_THRESHOLD = """
    UPDATE topics
    SET topic_relevance_threshold = $1,
        updated_at = NOW()
    WHERE id = $2
"""


# Scale factor that turns a median absolute deviation into a robust estimate
# of the standard deviation of a normal distribution.
_MAD_TO_SD = 1.4826


@dataclass(frozen=True)
class CalibrationResult:
    """A cutoff chosen from one topic's scores, with the numbers behind it."""

    cutoff: float
    background: float
    spread: float
    standout: float
    item_count: int
    passing: int


@dataclass(frozen=True)
class CalibrationSkipped:
    """No cutoff can be chosen from one topic's scores, and why."""

    reason: Literal["too_few_items", "zero_spread"]
    item_count: int


def compute_calibrated_threshold(
    scores: Sequence[float],
    *,
    default: float,
    floor: float,
    k: float,
    min_items: int,
) -> CalibrationResult | CalibrationSkipped:
    """Choose the cutoff an item must reach to stand out from its topic's background.

    The background is the median score and the spread is the MAD scaled to a
    standard deviation. An item stands out at background + k * spread. The
    cutoff is that value, capped at the global default and floored at floor,
    so calibration can only ever lower the cutoff.

    A narrow topic on broad feeds has a small relevant tail over a large
    off-topic background, so standout lands above the default and the default
    holds. A topic whose items are all scored low gets a lower cutoff, but
    only items that stand out from that low background pass.

    Fewer than min_items scores, or a zero spread, gives CalibrationSkipped:
    the caller keeps whatever cutoff the topic already has.
    """
    values = np.asarray(scores, dtype=np.float64)
    if values.size < min_items:
        return CalibrationSkipped(reason="too_few_items", item_count=int(values.size))
    background = float(np.median(values))
    spread = _MAD_TO_SD * float(np.median(np.abs(values - background)))
    if spread == 0.0:
        return CalibrationSkipped(reason="zero_spread", item_count=int(values.size))
    standout = background + k * spread
    cutoff = round(max(floor, min(default, standout)), 3)
    return CalibrationResult(
        cutoff=cutoff,
        background=background,
        spread=spread,
        standout=standout,
        item_count=int(values.size),
        passing=int(np.count_nonzero(values >= cutoff)),
    )


def calibrate_scores(scores: Sequence[float]) -> CalibrationResult | CalibrationSkipped:
    """compute_calibrated_threshold with the deployment's calibration settings."""
    return compute_calibrated_threshold(
        scores,
        default=settings.topic_relevance_threshold,
        floor=settings.relevance_calibration_floor,
        k=settings.relevance_calibration_noise_k,
        min_items=settings.relevance_calibration_min_items,
    )


async def calibrate_topic_thresholds(pool: asyncpg.Pool) -> int:
    """Set each topic's relevance cutoff from its own last 7 days of scores.

    See compute_calibrated_threshold for the rule. A topic that cannot be
    calibrated keeps its stored cutoff, and the skip is logged with a reason.
    Returns the number of topics updated.
    """
    updated = 0
    async with pool.acquire() as conn:
        rows = await conn.fetch(SQL_TOPIC_RELEVANCE_SCORES)

        for row in rows:
            topic_id = row["topic_id"]
            topic_name = row["topic_name"]
            old = row["current_threshold"]
            result = calibrate_scores([float(score) for score in row["scores"]])

            if isinstance(result, CalibrationSkipped):
                log.info(
                    "relevance.calibration_skipped",
                    topic_id=topic_id,
                    topic_name=topic_name,
                    reason=result.reason,
                    item_count=result.item_count,
                    min_items=settings.relevance_calibration_min_items,
                    current_threshold=float(old) if old is not None else None,
                )
                continue

            analyst_topic_threshold.labels(
                topic_id=topic_id,
                topic_name=topic_name,
            ).set(result.cutoff)

            # Skip the write if the cutoff hasn't changed meaningfully
            if old is not None and abs(float(old) - result.cutoff) < 0.005:
                continue

            await conn.execute(SQL_UPDATE_TOPIC_THRESHOLD, result.cutoff, topic_id)
            updated += 1

            log.info(
                "relevance.threshold_calibrated",
                topic_id=topic_id,
                topic_name=topic_name,
                method="background_standout",
                old_threshold=float(old) if old is not None else None,
                new_threshold=result.cutoff,
                background=round(result.background, 4),
                spread=round(result.spread, 4),
                standout=round(result.standout, 4),
                default=settings.topic_relevance_threshold,
                item_count=result.item_count,
                passing=result.passing,
            )

    if not rows:
        log.info(
            "relevance.calibration_skipped",
            reason="no topics with scored items in the last 7 days",
        )

    return updated


def build_topic_query_text(name: str, keywords: list[str]) -> str:
    """Combine topic name + keywords into a single query string for embedding.

    Same logic as backfill._build_query_text — inlined to avoid circular import.
    """
    parts = [name] + list(keywords)
    return " ".join(parts)


def build_topic_query_embedding(name: str, keywords: list[str]) -> list[float]:
    """Encode topic name + keywords into a single embedding vector."""
    query_text = build_topic_query_text(name, keywords)
    return encode_text(query_text)


def compute_topic_relevance(
    content_embedding: list[float],
    topic_query_embedding: list[float],
) -> float:
    """Cosine similarity between content embedding and topic query embedding.

    Both vectors are L2-normalized by encode_text(), so cosine similarity
    equals the dot product. Returns float in [-1.0, 1.0]; practically
    [0.0, 1.0] for same-language text.
    """
    a = np.asarray(content_embedding, dtype=np.float32)
    b = np.asarray(topic_query_embedding, dtype=np.float32)
    return float(np.dot(a, b))


def resolve_threshold(per_topic: float | None) -> float:
    """Return per-topic override if set, else global default from settings."""
    if per_topic is not None:
        return per_topic
    return settings.topic_relevance_threshold
