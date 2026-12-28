"""Incremental clustering pipeline (Phase 2, criteria 2.1–2.10).

Responsibilities:
  - Assign NEW items to existing cluster centroids (O(new × clusters))
  - Run Leiden community detection on truly unassigned items
  - Full cluster when no existing clusters (fresh topics)
  - Compute embedding centroid per cluster
  - Count distinct platforms (independent_source_count)
  - Upsert rows into narrative_clusters table

Algorithm:
  Leiden community detection on a blended similarity graph.
  Edges form between article pairs with blended similarity >= threshold.
  Blended similarity = (1-w) * cosine_sim + w * entity_minhash_sim.
  Leiden optimises modularity to find well-connected communities.

Performance:
  - Current items per cycle: O(new_items × existing_clusters) — NOT O(N²)
  - Full cluster fallback: O(N²) — only for fresh topics or staleness trigger
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime
from typing import NamedTuple

import asyncpg
import igraph as ig
import leidenalg
import numpy as np
import structlog
from anveshak.clock import resolve_reference_time
from anveshak.db import DBConnection

from .entity_minhash import minhash_similarity_matrix
from .metrics import analyst_clustering_edges, analyst_clustering_items
from .settings import settings

log = structlog.get_logger(__name__)

# ---------------------------------------------------------------------------
# SQL — module-level constants
# ---------------------------------------------------------------------------


def cluster_eligible_predicate(relevance_threshold: str) -> str:
    """SQL predicate for a content item (alias ``ci``) clustering may read.

    The item is embedded, fully translated, not low_quality, and clears the
    topic relevance gate. A NULL relevance score is admitted: it predates
    scoring, and backfill_relevance_scores fills it. relevance_threshold is
    the SQL expression the score is compared against, a bind parameter or an
    expression over one, never a value.

    Every consumer that judges an item against what clustering did with it,
    such as the contradiction pass in credibility.py, builds its filter from
    this, so the two definitions of eligible cannot drift.
    """
    return f"""ci.embedding IS NOT NULL
      AND ci.translation_pending_from IS NULL
      AND ci.content_quality <> 'low_quality'
      AND (ci.topic_relevance_score IS NULL
           OR ci.topic_relevance_score >= {relevance_threshold})"""


# Every pairing of a content item with a topic it belongs to: the topic that
# collected it, and every topic backfill linked it to through
# topic_content_items. A pair appears twice when backfill linked an item to the
# topic that collected it, so a consumer that counts pairs counts DISTINCT items.
#
# This relation is the one definition of "the items in a topic". Clustering
# reads one topic through topic_items_predicate, which filters it; the
# contradiction pass in credibility.py joins it to read every topic at once.
# Both forms let the planner use an equality join or an indexed lookup, where
# an OR across the two tables forces a nested loop over every item and topic.
SQL_TOPIC_MEMBERSHIP = """(SELECT id AS content_item_id, topic_id FROM content_items
          UNION ALL
          SELECT content_item_id, topic_id FROM topic_content_items)"""


def topic_items_predicate(topic: str) -> str:
    """SQL predicate for a content item (alias ``ci``) that belongs to a topic.

    Filters SQL_TOPIC_MEMBERSHIP, so an item belongs to the topic that
    collected it and to every topic backfill linked it to. topic is the SQL
    expression for the topic id, a bind parameter or a column, never a value.
    """
    return f"""ci.id IN (SELECT content_item_id FROM {SQL_TOPIC_MEMBERSHIP} m
                  WHERE m.topic_id = {topic})"""  # nosec B608 - callers pass SQL constants only


_ELIGIBLE = cluster_eligible_predicate("$2")
_IN_TOPIC = topic_items_predicate("$1")

SQL_TOPIC_EMBEDDINGS = f"""
    SELECT ci.id AS content_item_id,
           ci.embedding::text AS embedding_text,
           ci.source_id,
           ci.entity_minhash
    FROM content_items ci
    JOIN sources s ON ci.source_id = s.id
    WHERE {_IN_TOPIC}
      AND {_ELIGIBLE}
    ORDER BY ci.captured_at ASC
"""  # nosec B608 - interpolates module constants only, never input

SQL_TOPIC_EMBEDDINGS_WINDOWED = f"""
    SELECT ci.id AS content_item_id,
           ci.embedding::text AS embedding_text,
           ci.source_id,
           ci.entity_minhash
    FROM content_items ci
    JOIN sources s ON ci.source_id = s.id
    WHERE {_IN_TOPIC}
      AND {_ELIGIBLE}
      AND ci.captured_at >= $4::timestamptz - MAKE_INTERVAL(days => $3)
    ORDER BY ci.captured_at ASC
"""  # nosec B608 - interpolates module constants only, never input

# Load only items not yet assigned to any cluster
SQL_UNCLUSTERED_EMBEDDINGS_WINDOWED = f"""
    SELECT ci.id AS content_item_id,
           ci.embedding::text AS embedding_text,
           ci.source_id,
           ci.entity_minhash
    FROM content_items ci
    JOIN sources s ON ci.source_id = s.id
    WHERE {_IN_TOPIC}
      AND ci.narrative_cluster_id IS NULL
      AND {_ELIGIBLE}
      AND ci.captured_at >= $4::timestamptz - MAKE_INTERVAL(days => $3)
    ORDER BY ci.captured_at ASC
"""  # nosec B608 - interpolates module constants only, never input

SQL_UNCLUSTERED_EMBEDDINGS = f"""
    SELECT ci.id AS content_item_id,
           ci.embedding::text AS embedding_text,
           ci.source_id,
           ci.entity_minhash
    FROM content_items ci
    JOIN sources s ON ci.source_id = s.id
    WHERE {_IN_TOPIC}
      AND ci.narrative_cluster_id IS NULL
      AND {_ELIGIBLE}
    ORDER BY ci.captured_at ASC
"""  # nosec B608 - interpolates module constants only, never input

# Load existing cluster centroids for incremental assignment
SQL_CLUSTER_CENTROIDS = """
    SELECT id AS cluster_id,
           embedding_centroid::text AS centroid_text,
           independent_source_count,
           item_count
    FROM narrative_clusters
    WHERE topic_id = $1 AND archived_at IS NULL
"""

# Recompute a missing centroid from the cluster's own members.
#
# A cluster with a NULL embedding_centroid can never be matched by
# assign_to_nearest_cluster, so new content only ever reaches it through a full
# re-cluster. Members already carry embeddings, so the centroid the cluster was
# meant to have is recoverable: it is the L2-normalised mean of those vectors,
# which is exactly what compute_centroid() produces on the write path.
#
# updated_at is deliberately not touched. It drives cluster archival by
# staleness, and backfilling a centroid is a repair, not new activity.
SQL_BACKFILL_NULL_CENTROIDS = """
    UPDATE narrative_clusters nc
    SET embedding_centroid = sub.centroid
    FROM (
        SELECT ci.narrative_cluster_id AS cluster_id,
               l2_normalize(AVG(ci.embedding)) AS centroid
        FROM content_items ci
        JOIN narrative_clusters c ON c.id = ci.narrative_cluster_id
        WHERE c.topic_id = $1
          AND c.archived_at IS NULL
          AND c.embedding_centroid IS NULL
          AND ci.embedding IS NOT NULL
        GROUP BY ci.narrative_cluster_id
    ) sub
    WHERE nc.id = sub.cluster_id
      AND nc.embedding_centroid IS NULL
    RETURNING nc.id
"""

# Get distinct sources in a cluster (for ISC — counts independent sources, not platforms)
SQL_CLUSTER_ITEM_SOURCES = """
    SELECT ci.id, ci.source_id
    FROM content_items ci
    WHERE ci.narrative_cluster_id = $1
"""

SQL_UPSERT_CLUSTER = """
    INSERT INTO narrative_clusters (
        id, topic_id, label, item_count, embedding_centroid,
        independent_source_count, created_at, updated_at, labels
    )
    VALUES ($1, $2, $3, $4, $5::vector, $6, $7, $7,
            '{"classification":"OPEN","domain":"osint","owner_org":"anveshak"}'::jsonb)
    ON CONFLICT (id) DO UPDATE
        SET item_count              = EXCLUDED.item_count,
            -- The pass writing this row has just formed it from live,
            -- unclustered members, so it is live whatever it was before.
            -- Readers all filter archived_at IS NULL, and a stale archive
            -- here hides the cluster from the signal engine.
            archived_at             = NULL,
            embedding_centroid      = EXCLUDED.embedding_centroid,
            independent_source_count = EXCLUDED.independent_source_count,
            -- Monotonic, never moved backwards. A Replay pass runs at a past
            -- reference time, and a plain assignment would drag a live
            -- cluster's updated_at into the past, where the scheduler's
            -- staleness archival would then collect it.
            updated_at              = GREATEST(narrative_clusters.updated_at,
                                               EXCLUDED.updated_at)
"""

SQL_LINK_ITEMS_TO_CLUSTER = """
    UPDATE content_items
    SET narrative_cluster_id = $1,
        updated_at = GREATEST(updated_at, $2)
    WHERE id = ANY($3::text[])
"""

SQL_UPDATE_CLUSTER_STATS = """
    UPDATE narrative_clusters
    SET item_count = $2,
        independent_source_count = $3,
        embedding_centroid = $4::vector,
        updated_at = GREATEST(updated_at, $5)
    WHERE id = $1
"""

SQL_TOPIC_CLUSTER_COUNT = """
    SELECT COUNT(*) FROM narrative_clusters WHERE topic_id = $1
"""


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


class EmbeddingRow(NamedTuple):
    content_item_id: str
    vector: np.ndarray
    source_id: str
    entity_minhash: list[int] | None


class ClusterCentroid(NamedTuple):
    cluster_id: str
    vector: np.ndarray
    isc: int
    item_count: int


class ClusterData(NamedTuple):
    content_item_ids: list[str]
    source_ids: list[str]
    centroid: np.ndarray


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _parse_pgvector(text: str) -> np.ndarray:
    """Parse pgvector '[x1,x2,...]' text representation to numpy array."""
    return np.fromstring(text.strip("[]"), sep=",", dtype=np.float32)


def _vec_to_pgvector(arr: np.ndarray) -> str:
    """Format numpy array as pgvector literal string."""
    return "[" + ",".join(f"{x:.8f}" for x in arr.tolist()) + "]"


def _compute_blended_similarity(rows: list[EmbeddingRow]) -> np.ndarray:
    """Compute blended similarity matrix: (1-w)*cosine + w*entity_minhash.

    Embeddings are L2-normalised so cosine_similarity = dot(a, b).
    Items without entity minhash fall back to cosine-only.
    """
    matrix = np.vstack([r.vector for r in rows]).astype(np.float64)
    cosine_sim = matrix @ matrix.T
    np.clip(cosine_sim, -1.0, 1.0, out=cosine_sim)

    w = settings.entity_blend_weight
    minhash_list = [r.entity_minhash for r in rows]
    minhash_count = sum(1 for m in minhash_list if m is not None)

    if w > 0 and minhash_count >= 2:
        entity_sim = minhash_similarity_matrix(minhash_list)
        has_minhash = np.array([m is not None for m in minhash_list])
        blend_mask = np.outer(has_minhash, has_minhash).astype(np.float64)
        blended = np.where(
            blend_mask > 0,
            (1.0 - w) * cosine_sim + w * entity_sim,
            cosine_sim,
        )
    else:
        blended = cosine_sim

    return blended


# ---------------------------------------------------------------------------
# Load functions
# ---------------------------------------------------------------------------


async def load_embeddings(
    topic_id: str,
    pool: asyncpg.Pool,
    window_days: int = 0,
    relevance_threshold: float = 0.0,
    now: datetime | None = None,
) -> list[EmbeddingRow]:
    """Fetch ALL content_item embeddings for a topic (criteria 2.2).

    The window is measured back from `now`, the moment the calling pass runs
    at, which defaults to the current time. Already resolved by the caller:
    the override guard sits at the entry point, not here. See ADR 0003.
    """
    now = now if now is not None else datetime.now(UTC)
    async with pool.acquire() as conn:
        if window_days > 0:
            rows = await conn.fetch(
                SQL_TOPIC_EMBEDDINGS_WINDOWED,
                topic_id,
                relevance_threshold,
                window_days,
                now,
            )
        else:
            rows = await conn.fetch(SQL_TOPIC_EMBEDDINGS, topic_id, relevance_threshold)
    return _parse_embedding_rows(rows)


async def load_unclustered_embeddings(
    topic_id: str,
    pool: asyncpg.Pool,
    window_days: int = 0,
    relevance_threshold: float = 0.0,
    now: datetime | None = None,
) -> list[EmbeddingRow]:
    """Fetch only items NOT yet assigned to a cluster.

    The window is measured back from `now`, the moment the calling pass runs
    at, which defaults to the current time. Already resolved by the caller:
    the override guard sits at the entry point, not here. See ADR 0003.
    """
    now = now if now is not None else datetime.now(UTC)
    async with pool.acquire() as conn:
        if window_days > 0:
            rows = await conn.fetch(
                SQL_UNCLUSTERED_EMBEDDINGS_WINDOWED,
                topic_id,
                relevance_threshold,
                window_days,
                now,
            )
        else:
            rows = await conn.fetch(SQL_UNCLUSTERED_EMBEDDINGS, topic_id, relevance_threshold)
    return _parse_embedding_rows(rows)


async def backfill_missing_centroids(topic_id: str, pool: asyncpg.Pool) -> list[str]:
    """Recompute centroids for clusters that have none but do have member embeddings.

    Returns the ids repaired. A cluster whose members carry no embeddings cannot
    be repaired here and is reported by load_cluster_centroids instead.
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(SQL_BACKFILL_NULL_CENTROIDS, topic_id)

    repaired = [row["id"] for row in rows]
    if repaired:
        log.info(
            "clustering.centroid_backfilled",
            topic_id=topic_id,
            count=len(repaired),
            cluster_ids=repaired[:10],
        )
    return repaired


async def load_cluster_centroids(
    topic_id: str,
    pool: asyncpg.Pool,
) -> list[ClusterCentroid]:
    """Load existing cluster centroids for a topic.

    A cluster with no centroid is skipped, since there is nothing to compare new
    content against. That is reported separately from a centroid that fails to
    parse: the first means the centroid was never computed and the cluster is
    unreachable by incremental assignment, the second means the stored value is
    corrupt. Both used to log clustering.bad_centroid, which read like corruption
    in the far more common first case.
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(SQL_CLUSTER_CENTROIDS, topic_id)

    result = []
    missing: list[str] = []
    for row in rows:
        if row["centroid_text"] is None:
            missing.append(row["cluster_id"])
            continue
        try:
            vec = _parse_pgvector(row["centroid_text"])
            result.append(
                ClusterCentroid(
                    cluster_id=row["cluster_id"],
                    vector=vec,
                    isc=row["independent_source_count"],
                    item_count=row["item_count"],
                )
            )
        except Exception as exc:
            log.warning(
                "clustering.bad_centroid",
                cluster_id=row["cluster_id"],
                error=str(exc),
            )

    if missing:
        # One line per cycle rather than one per cluster: on a topic carrying
        # centroid-less seed data this fired on every pass.
        log.warning(
            "clustering.centroid_missing",
            topic_id=topic_id,
            count=len(missing),
            cluster_ids=missing[:10],
            hint=(
                "these clusters have no member embeddings to rebuild from, so new "
                "content can only reach them through a full re-cluster"
            ),
        )
    return result


def _parse_embedding_rows(rows: list) -> list[EmbeddingRow]:
    """Parse DB rows into EmbeddingRow list."""
    result = []
    for row in rows:
        try:
            vec = _parse_pgvector(row["embedding_text"])
            minhash = list(row["entity_minhash"]) if row.get("entity_minhash") else None
            result.append(
                EmbeddingRow(
                    content_item_id=row["content_item_id"],
                    vector=vec,
                    source_id=row["source_id"],
                    entity_minhash=minhash,
                )
            )
        except Exception as exc:
            log.warning(
                "clustering.bad_embedding",
                content_item_id=row["content_item_id"],
                error=str(exc),
            )
    return result


# ---------------------------------------------------------------------------
# Core functions
# ---------------------------------------------------------------------------


def find_narrative_clusters(
    rows: list[EmbeddingRow],
) -> tuple[dict[int, list[int]], int]:
    """Find narrative clusters using Leiden community detection.

    Builds a similarity graph where edges connect article pairs with
    blended similarity >= threshold, then runs Leiden to find communities.
    Communities smaller than clustering_min_cluster_size are discarded.

    Returns (groups: community_label → row indices, edge_count).
    """
    min_size = settings.clustering_min_cluster_size
    if len(rows) < min_size:
        log.info(
            "clustering.insufficient_items",
            count=len(rows),
            min_required=min_size,
        )
        return {}, 0

    sim_matrix = _compute_blended_similarity(rows)
    threshold = settings.clustering_similarity_threshold

    # Build igraph from similarity matrix: edges where sim >= threshold
    n = len(rows)
    edges = []
    weights = []
    for i in range(n):
        for j in range(i + 1, n):
            if sim_matrix[i, j] >= threshold:
                edges.append((i, j))
                weights.append(float(sim_matrix[i, j]))

    if not edges:
        log.info(
            "clustering.no_edges_above_threshold",
            item_count=n,
            threshold=threshold,
        )
        return {}, 0

    graph = ig.Graph(n=n, edges=edges, directed=False)
    graph.es["weight"] = weights

    # Leiden community detection optimising modularity
    partition = leidenalg.find_partition(
        graph,
        leidenalg.ModularityVertexPartition,
        weights="weight",
    )

    groups: dict[int, list[int]] = {}
    for label, members in enumerate(partition):
        if len(members) >= min_size:
            groups[label] = list(members)

    return groups, len(edges)


def assign_to_nearest_cluster(
    new_rows: list[EmbeddingRow],
    centroids: list[ClusterCentroid],
    threshold: float,
) -> tuple[dict[str, list[EmbeddingRow]], list[EmbeddingRow]]:
    """Assign new items to nearest existing cluster if similarity >= threshold.

    Returns:
        assigned: {cluster_id: [items to add]}
        unassigned: items that didn't match any cluster
    """
    assigned: dict[str, list[EmbeddingRow]] = {}
    unassigned: list[EmbeddingRow] = []

    for row in new_rows:
        best_sim = -1.0
        best_cluster_id: str | None = None

        for centroid in centroids:
            sim = float(np.dot(row.vector, centroid.vector))
            if sim > best_sim:
                best_sim = sim
                best_cluster_id = centroid.cluster_id

        if best_sim >= threshold and best_cluster_id:
            assigned.setdefault(best_cluster_id, []).append(row)
        else:
            unassigned.append(row)

    return assigned, unassigned


def compute_centroid(vectors: list[np.ndarray]) -> np.ndarray:
    """Mean of embedding vectors, L2-normalised (criteria 2.4)."""
    centroid = np.mean(np.vstack(vectors), axis=0)
    norm = np.linalg.norm(centroid)
    if norm > 0:
        centroid = centroid / norm
    return centroid.astype(np.float32)


def count_independent_sources(source_ids: list[str]) -> int:
    """Count distinct sources in a cluster (criteria 2.5).

    Counts distinct source_id values, not platforms. Three RSS sources
    reporting the same narrative = ISC 3, not ISC 1.

    Pure function — unit-testable without DB.
    """
    return len(set(source_ids))


def count_sources_excluding_duplicates(
    content_item_ids: list[str],
    source_ids: list[str],
    duplicate_ids: set[str],
) -> int:
    """Count distinct sources, leaving out near-duplicate copies.

    An item in duplicate_ids is the 'b' side of a near-duplicate pair, so the
    outlet that carried it republished someone else's text rather than
    confirming it independently. When every item is a copy, all are counted,
    because a cluster with no canonical item still has at least its sources.

    The one rule for a cluster's independent_source_count, whether the cluster
    was formed by Leiden or grown by incremental assignment.
    """
    kept = [sid for cid, sid in zip(content_item_ids, source_ids) if cid not in duplicate_ids]
    return count_independent_sources(kept or source_ids)


def cluster_id_for_members(topic_id: str, content_item_ids: list[str]) -> str:
    """Derive a narrative cluster's ID from the topic and its member items.

    A Leiden community index restarts at 0 on every pass, so an ID built from
    it let a later pass overwrite an earlier cluster on the same topic. Only
    unclustered items enter Leiden, so a member-derived ID repeats only when
    the same items form the same cluster again, as on a retried transaction or
    a replay, and that is the one case where the upsert should update the row.

    The member IDs are hashed so the uuid5 name stays short for large
    clusters. The "anveshak:cluster:" prefix keeps these IDs apart from the
    old "{topic_id}:{index}" ones, so an existing row can never collide.
    """
    members = hashlib.sha256("\n".join(sorted(content_item_ids)).encode()).hexdigest()
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"anveshak:cluster:{topic_id}:{members}"))


def build_cluster_data(
    rows: list[EmbeddingRow],
    indices: list[int],
) -> ClusterData:
    """Assemble ClusterData from community row indices."""
    content_item_ids = [rows[i].content_item_id for i in indices]
    source_ids = [rows[i].source_id for i in indices]
    vectors = [rows[i].vector for i in indices]
    centroid = compute_centroid(vectors)
    return ClusterData(
        content_item_ids=content_item_ids,
        source_ids=source_ids,
        centroid=centroid,
    )


# ---------------------------------------------------------------------------
# DB write
# ---------------------------------------------------------------------------


async def upsert_cluster(
    conn: DBConnection,
    topic_id: str,
    cluster_id: str,
    cluster_data: ClusterData,
    label: str,
    now: datetime,
    duplicate_ids: set[str] | None = None,
) -> None:
    """Persist a narrative cluster and link its content items (criteria 2.4, 2.5).

    When duplicate_ids is provided, items in that set are excluded from
    independent_source_count to prevent near-duplicate inflation.
    item_count remains the total for transparency.
    """
    centroid_str = _vec_to_pgvector(cluster_data.centroid)

    isc = count_sources_excluding_duplicates(
        cluster_data.content_item_ids, cluster_data.source_ids, duplicate_ids or set()
    )

    await conn.execute(
        SQL_UPSERT_CLUSTER,
        cluster_id,
        topic_id,
        label,
        len(cluster_data.content_item_ids),
        centroid_str,
        isc,
        now,
    )

    await conn.execute(
        SQL_LINK_ITEMS_TO_CLUSTER,
        cluster_id,
        now,
        cluster_data.content_item_ids,
    )

    log.info(
        "clustering.cluster_upserted",
        cluster_id=cluster_id,
        topic_id=topic_id,
        item_count=len(cluster_data.content_item_ids),
        independent_source_count=isc,
    )


async def update_cluster_with_assignments(
    pool: asyncpg.Pool,
    cluster_id: str,
    new_items: list[EmbeddingRow],
    existing_centroid: np.ndarray,
    existing_item_count: int,
    now: datetime | None = None,
) -> int:
    """Add new items to an existing cluster, update centroid and ISC.

    Returns updated ISC. `now` is the reference time the rows are stamped
    with, defaulting to the current time. See ADR 0003.
    """
    now = now if now is not None else datetime.now(UTC)
    new_item_ids = [r.content_item_id for r in new_items]

    async with pool.acquire() as conn:
        # Assign items to cluster
        await conn.execute(SQL_LINK_ITEMS_TO_CLUSTER, cluster_id, now, new_item_ids)

        # Recompute centroid as weighted average of old + new
        new_vectors = [r.vector for r in new_items]
        # Weighted: old centroid counts for existing_item_count items
        raw = (existing_centroid * existing_item_count + np.sum(new_vectors, axis=0)) / (
            existing_item_count + len(new_items)
        )
        norm = np.linalg.norm(raw)
        updated_centroid = (raw / norm if norm > 0 else raw).astype(np.float32)

        # Recount every item now in the cluster by the same near-duplicate
        # rule a Leiden pass applies, or the count depends on how the cluster
        # last grew and a republished copy inflates it.
        from .dedup import get_duplicate_ids_for_cluster

        item_rows = await conn.fetch(SQL_CLUSTER_ITEM_SOURCES, cluster_id)
        item_ids = [r["id"] for r in item_rows]
        duplicate_ids = await get_duplicate_ids_for_cluster(item_ids, conn)
        updated_isc = count_sources_excluding_duplicates(
            item_ids, [r["source_id"] for r in item_rows], duplicate_ids
        )

        updated_count = existing_item_count + len(new_items)
        centroid_str = _vec_to_pgvector(updated_centroid)

        await conn.execute(
            SQL_UPDATE_CLUSTER_STATS,
            cluster_id,
            updated_count,
            updated_isc,
            centroid_str,
            now,
        )

    log.info(
        "clustering.incremental_assigned",
        cluster_id=cluster_id,
        new_items=len(new_items),
        updated_isc=updated_isc,
        updated_count=updated_count,
    )
    return updated_isc


# ---------------------------------------------------------------------------
# Top-level orchestrator (called from ARQ job / scheduler)
# ---------------------------------------------------------------------------

SQL_GET_TOPIC_RELEVANCE_THRESHOLD = """
    SELECT topic_relevance_threshold FROM topics WHERE id = $1
"""


async def run_clustering(
    topic_id: str,
    pool: asyncpg.Pool,
    reference_time: datetime | None = None,
) -> list[str]:
    """Incremental clustering for a topic.

    Flow:
      1. Load unclustered items only (narrative_cluster_id IS NULL)
      2. If existing clusters exist → try assigning to nearest centroid
      3. Run Leiden only on truly unassigned items
      4. If no existing clusters → full Leiden on all unclustered items
      5. Returns list of cluster_ids created or updated

    Criteria 2.1–2.5, 2.9.

    reference_time is the time this pass treats as now. It bounds the content
    window and stamps every cluster row, so one pass reads and writes a single
    consistent moment. Defaults to the current time. See ADR 0003.
    """
    from .relevance import resolve_threshold

    now = resolve_reference_time(reference_time)

    async with pool.acquire() as conn:
        per_topic = await conn.fetchval(SQL_GET_TOPIC_RELEVANCE_THRESHOLD, topic_id)
    threshold = resolve_threshold(per_topic)

    # Step 1: Load only unclustered items
    new_rows = await load_unclustered_embeddings(
        topic_id,
        pool,
        window_days=settings.clustering_window_days,
        relevance_threshold=threshold,
        now=now,
    )

    if not new_rows:
        return []

    # Step 2: Load existing cluster centroids, repairing any that were never
    # computed first, so those clusters stay reachable by incremental assignment.
    await backfill_missing_centroids(topic_id, pool)
    centroids = await load_cluster_centroids(topic_id, pool)
    cluster_ids: list[str] = []
    assigned_count = 0

    if centroids:
        # --- Incremental path: assign to existing clusters first ---
        assigned, unassigned = assign_to_nearest_cluster(
            new_rows,
            centroids,
            settings.cluster_assign_threshold,
        )

        # Update each cluster with newly assigned items
        centroid_map = {c.cluster_id: c for c in centroids}
        for cluster_id, items in assigned.items():
            c = centroid_map[cluster_id]
            await update_cluster_with_assignments(
                pool,
                cluster_id,
                items,
                c.vector,
                c.item_count,
                now=now,
            )
            cluster_ids.append(cluster_id)

        assigned_count = sum(len(v) for v in assigned.values())
        if assigned:
            log.info(
                "clustering.incremental_complete",
                topic_id=topic_id,
                assigned_items=assigned_count,
                clusters_updated=len(assigned),
                unassigned_items=len(unassigned),
            )

        # Run Leiden only on items that didn't match any centroid
        if unassigned:
            min_size = settings.clustering_min_cluster_size
            if len(unassigned) >= min_size:
                new_cluster_ids = await _leiden_and_persist(
                    topic_id,
                    pool,
                    unassigned,
                    now=now,
                )
                cluster_ids.extend(new_cluster_ids)
            else:
                log.info(
                    "clustering.unassigned_below_threshold",
                    topic_id=topic_id,
                    unassigned=len(unassigned),
                    min_required=min_size,
                )
    else:
        # --- Fresh topic: full Leiden on all unclustered items ---
        new_cluster_ids = await _leiden_and_persist(
            topic_id,
            pool,
            new_rows,
            now=now,
        )
        cluster_ids.extend(new_cluster_ids)

    # Update pipeline funnel gauges
    unassigned_count = len(new_rows) - assigned_count
    analyst_clustering_items.labels(topic_id=topic_id, status="assigned").set(assigned_count)
    analyst_clustering_items.labels(topic_id=topic_id, status="unassigned").set(unassigned_count)

    if cluster_ids:
        log.info(
            "clustering.topic_done",
            topic_id=topic_id,
            clusters=len(cluster_ids),
        )

    return cluster_ids


async def _leiden_and_persist(
    topic_id: str,
    pool: asyncpg.Pool,
    rows: list[EmbeddingRow],
    now: datetime | None = None,
) -> list[str]:
    """Run Leiden community detection on items and persist resulting clusters.

    `now` stamps every cluster written by this pass, defaulting to the current
    time. See ADR 0003.
    """
    groups, edge_count = find_narrative_clusters(rows)
    analyst_clustering_edges.labels(topic_id=topic_id).set(edge_count)
    if not groups:
        log.info("clustering.no_clusters_formed", topic_id=topic_id, item_count=len(rows))
        return []

    now = now if now is not None else datetime.now(UTC)
    cluster_ids: list[str] = []

    async with pool.acquire() as conn:
        existing_count = await conn.fetchval(SQL_TOPIC_CLUSTER_COUNT, topic_id)

        from .dedup import get_duplicate_ids_for_cluster

        all_item_ids = [r.content_item_id for r in rows]
        duplicate_ids = await get_duplicate_ids_for_cluster(all_item_ids, conn)

        async with conn.transaction():
            for community_label, indices in groups.items():
                cluster_data = build_cluster_data(rows, indices)
                cluster_id = cluster_id_for_members(topic_id, cluster_data.content_item_ids)
                fallback_label = f"Cluster {existing_count + community_label + 1}"

                await upsert_cluster(
                    conn=conn,
                    topic_id=topic_id,
                    cluster_id=cluster_id,
                    cluster_data=cluster_data,
                    label=fallback_label,
                    now=now,
                    duplicate_ids=duplicate_ids,
                )
                cluster_ids.append(cluster_id)

    return cluster_ids
