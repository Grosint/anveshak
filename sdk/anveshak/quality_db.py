"""The one way a stored quality verdict changes (ADR 0011).

A writer decides a verdict at insert. After that, apply_verdict is the only
code that updates content_quality on an existing row, so what a change of
verdict implies happens on every path that changes one:

- A low_quality verdict clears everything derived from the text: embedding,
  translation and its pending chunks, relevance, entity MinHash, stance,
  hostility, the cluster link, extracted entities and near-duplicate pairs. The cluster it leaves is
  recounted at once, so the hidden item stops counting toward the signal
  threshold before the next clustering pass. Readers of those are then clean
  by construction. It clears on every low_quality verdict, not
  only on a change from good, because rows marked low_quality before this
  module kept their embeddings and entities.
- A good verdict on a row that has never been analysed enqueues
  analyse_content, whether the row was just upgraded or was skipped by a
  rule that no longer rejects it.

The text itself is kept, so an analyst can still open a hidden item.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import structlog

from .db import DBConnection
from .jobs import enqueue_analyse_content
from .quality import QualityVerdict

log = structlog.get_logger(__name__)

SQL_LOCK_ITEM = """
    SELECT content_quality, narrative_cluster_id,
           embedding IS NOT NULL AS analysed
    FROM content_items
    WHERE id = $1
    FOR UPDATE
"""

SQL_SET_VERDICT = """
    UPDATE content_items
    SET content_quality = $2,
        quality_gate = $3,
        quality_ruleset = $4,
        updated_at = NOW()
    WHERE id = $1
"""

# The predicate every reader of clustering, signal and RAG input applies, so an
# item whose translation is still being completed a chunk at a time is not
# clustered on half its text. Readers spell it out in their SQL literals,
# qualified by their own alias, and
# tests/contracts/test_translation_complete_gate.py holds every reader to it.
SQL_TRANSLATION_COMPLETE = "translation_pending_from IS NULL"

# Clearing translation_pending_from also stops a chunk chain: a queued
# translate_chunk compares the offset it carries against this column, and
# finds NULL.
SQL_CLEAR_DERIVED = """
    UPDATE content_items
    SET embedding = NULL,
        translated_text = NULL,
        translation_model = NULL,
        translation_pending_from = NULL,
        translation_pending_since = NULL,
        topic_relevance_score = NULL,
        entity_minhash = NULL,
        stance = NULL,
        hostility = NULL,
        narrative_cluster_id = NULL
    WHERE id = $1
"""

SQL_DELETE_ENTITIES = "DELETE FROM extracted_entities WHERE content_item_id = $1"

SQL_DELETE_NEAR_DUPLICATES = """
    DELETE FROM near_duplicates WHERE content_item_a_id = $1 OR content_item_b_id = $1
"""


# The cluster's figures over the members it still has. The independent source
# count follows count_sources_excluding_duplicates in the analyst's
# clustering module, the one rule for it: a member that is the 'b' side of a
# near-duplicate pair with another member republished it and is left out,
# unless every member is such a copy. The SDK cannot import the analyst, so
# tests/integration/test_apply_verdict.py pins the two to the same answer.
SQL_RECOUNT_CLUSTER = """
    WITH members AS (
        SELECT id, source_id, embedding
        FROM content_items
        WHERE narrative_cluster_id = $1
    ),
    copies AS (
        SELECT nd.content_item_b_id AS id
        FROM near_duplicates nd
        JOIN members a ON a.id = nd.content_item_a_id
        JOIN members b ON b.id = nd.content_item_b_id
    ),
    kept AS (
        SELECT source_id FROM members WHERE id NOT IN (SELECT id FROM copies)
    )
    UPDATE narrative_clusters
    SET item_count = (SELECT COUNT(*) FROM members),
        independent_source_count = CASE
            WHEN EXISTS (SELECT 1 FROM kept)
                THEN (SELECT COUNT(DISTINCT source_id) FROM kept)
            ELSE (SELECT COUNT(DISTINCT source_id) FROM members)
        END,
        embedding_centroid = COALESCE(
            (SELECT l2_normalize(AVG(embedding)) FROM members WHERE embedding IS NOT NULL),
            embedding_centroid
        ),
        updated_at = NOW()
    WHERE id = $1
"""


async def reset_derived(conn: DBConnection, item_id: str, cluster_id: str | None) -> None:
    """Clear everything derived from an item's text, leaving its verdict.

    Deletes its entities and near-duplicate pairs, clears the derived columns
    and recounts the cluster it leaves. The text and the verdict are kept, so
    analyse_content can derive it all again. Call inside a transaction that
    holds the row, as apply_verdict does.
    """
    await conn.execute(SQL_DELETE_ENTITIES, item_id)
    await conn.execute(SQL_DELETE_NEAR_DUPLICATES, item_id)
    await conn.execute(SQL_CLEAR_DERIVED, item_id)
    if cluster_id is not None:
        await conn.execute(SQL_RECOUNT_CLUSTER, cluster_id)


class VerdictChange(StrEnum):
    """What applying a verdict did to the stored quality."""

    DOWNGRADED = "downgraded"  # good to low_quality
    UPGRADED = "upgraded"  # low_quality to good
    RESTAMPED = "restamped"  # quality unchanged, gate and ruleset rewritten
    MISSING = "missing"  # no such row


def verdict_change(previous: str, quality: str) -> VerdictChange:
    """What storing quality over previous does to a row's stored quality."""
    if previous == quality:
        return VerdictChange.RESTAMPED
    return VerdictChange.DOWNGRADED if quality == "low_quality" else VerdictChange.UPGRADED


@dataclass(frozen=True)
class AppliedVerdict:
    """The outcome of apply_verdict."""

    change: VerdictChange
    enqueued: bool


async def apply_verdict(
    conn: DBConnection,
    item_id: str,
    verdict: QualityVerdict,
    *,
    arq_pool: Any | None,
) -> AppliedVerdict:
    """Store a new verdict on an existing row, with what the change implies.

    Runs its own transaction, a savepoint when the caller already holds one.
    analyse_content is enqueued after the write commits, so the job reads the
    new verdict; inside a caller's transaction it may run before the caller
    commits, so call this outside one where the upgrade path matters.

    arq_pool None is for a dry run or a script without Redis: the verdict is
    still written, and an item that would have been enqueued is logged.
    """
    async with conn.transaction():
        row = await conn.fetchrow(SQL_LOCK_ITEM, item_id)
        if row is None:
            return AppliedVerdict(change=VerdictChange.MISSING, enqueued=False)
        previous = row["content_quality"]
        await conn.execute(SQL_SET_VERDICT, item_id, verdict.quality, verdict.gate, verdict.ruleset)
        if verdict.quality == "low_quality":
            await reset_derived(conn, item_id, row["narrative_cluster_id"])
        # A low_quality verdict has just cleared the embedding.
        still_analysed = bool(row["analysed"]) and verdict.quality == "good"

    change = verdict_change(previous, verdict.quality)
    enqueued = False
    if verdict.quality == "good" and not still_analysed:
        if arq_pool is None:
            log.warning("quality.analysis_not_enqueued", item_id=item_id, reason="no arq pool")
        else:
            enqueued = await enqueue_analyse_content(arq_pool, item_id)
    return AppliedVerdict(change=change, enqueued=enqueued)
