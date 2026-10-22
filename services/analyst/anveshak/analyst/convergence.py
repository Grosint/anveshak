"""Cross-topic cluster convergence detection (Phase 6 — P2b).

Compares cluster centroids across different topics to detect when the same
narrative emerges independently in multiple monitoring topics.  Fires a
'cross_topic_convergence' signal when centroid cosine similarity exceeds
the configured threshold.

Design:
  - O(C²) on cluster centroids (not items) — bounded by active cluster count
  - Canonical pair ordering: topic_a < topic_b prevents duplicate comparisons
  - Reuses existing signals table and 24h dedup window
  - Gated by cross_topic_check_interval_s (0 = disabled)
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Any

import asyncpg
import structlog
from anveshak.clock import resolve_reference_time

from .metrics import analyst_signals_fired_total
from .settings import settings
from .signal_engine import _SIGNAL_TYPE_CROSS_TOPIC
from .signal_writer import SQL_INSERT_SIGNAL, earlier_signal_evidence, is_duplicate_signal

log = structlog.get_logger(__name__)

# ---------------------------------------------------------------------------
# SQL — module-level constants
# ---------------------------------------------------------------------------

SQL_CONVERGENT_CLUSTERS = """
    SELECT nc1.id            AS cluster_a_id,
           nc1.topic_id      AS topic_a_id,
           nc1.label         AS cluster_a_label,
           nc2.id            AS cluster_b_id,
           nc2.topic_id      AS topic_b_id,
           nc2.label         AS cluster_b_label,
           1 - (nc1.embedding_centroid <=> nc2.embedding_centroid) AS similarity
    FROM narrative_clusters nc1
    JOIN narrative_clusters nc2
        ON nc1.topic_id < nc2.topic_id
    JOIN topics t1 ON t1.id = nc1.topic_id
    JOIN topics t2 ON t2.id = nc2.topic_id
    WHERE nc1.embedding_centroid IS NOT NULL
      AND nc2.embedding_centroid IS NOT NULL
      AND nc1.archived_at IS NULL
      AND nc2.archived_at IS NULL
      AND t1.org_id = t2.org_id
      AND 1 - (nc1.embedding_centroid <=> nc2.embedding_centroid) >= $1
    ORDER BY similarity DESC
    LIMIT $2
"""


# ---------------------------------------------------------------------------
# Core functions
# ---------------------------------------------------------------------------


def names_a_new_partner_cluster(cluster_b_id: str, earlier: list[dict[str, Any]]) -> bool:
    """True when no earlier cross-topic signal on cluster A named cluster B.

    Two clusters converging is one finding. Reporting the same pair again
    each day would read as a new convergence each time (#73).
    """
    return all(e.get("cluster_b_id") != cluster_b_id for e in earlier)


async def check_cross_topic_convergence(
    pool: asyncpg.Pool,
    reference_time: datetime | None = None,
) -> int:
    """Detect and signal cross-topic cluster convergence.

    Returns count of signals fired. reference_time is the time this pass
    treats as now: it anchors dedup and stamps the Signal, so a convergence
    found during a Replay carries the date its evidence existed. Defaults to
    the current time. See ADR 0003.
    """
    threshold = settings.cross_topic_similarity_threshold
    max_pairs = settings.cross_topic_max_pairs
    fired = 0
    now = resolve_reference_time(reference_time)

    async with pool.acquire() as conn:
        pairs = await conn.fetch(SQL_CONVERGENT_CLUSTERS, threshold, max_pairs)

        for row in pairs:
            cluster_a_id: str = row["cluster_a_id"]

            # Dedup: same cluster_a + signal_type within 24h of the reference
            if await is_duplicate_signal(conn, cluster_a_id, _SIGNAL_TYPE_CROSS_TOPIC, now):
                continue
            earlier = await earlier_signal_evidence(
                conn, cluster_a_id, _SIGNAL_TYPE_CROSS_TOPIC, now
            )
            if not names_a_new_partner_cluster(row["cluster_b_id"], earlier):
                log.debug(
                    "convergence.unchanged_evidence_skipped",
                    cluster_a=cluster_a_id,
                    cluster_b=row["cluster_b_id"],
                )
                continue

            signal_id = str(uuid.uuid4())
            topic_a_id: str = row["topic_a_id"]
            similarity: float = row["similarity"]
            label_a: str = row["cluster_a_label"] or f"Cluster {cluster_a_id[:8]}"
            label_b: str = row["cluster_b_label"] or f"Cluster {row['cluster_b_id'][:8]}"

            description = (
                f"Cross-topic convergence: '{label_a}' (topic {topic_a_id[:8]}) "
                f"and '{label_b}' (topic {row['topic_b_id'][:8]}) "
                f"share {similarity:.0%} narrative similarity"
            )
            evidence = json.dumps(
                {
                    "cluster_a_id": cluster_a_id,
                    "cluster_b_id": row["cluster_b_id"],
                    "topic_a_id": topic_a_id,
                    "topic_b_id": row["topic_b_id"],
                    "similarity": round(similarity, 4),
                }
            )

            await conn.execute(
                SQL_INSERT_SIGNAL,
                signal_id,
                topic_a_id,  # signal belongs to topic_a
                cluster_a_id,
                _SIGNAL_TYPE_CROSS_TOPIC,
                description,
                evidence,
                now,
            )

            analyst_signals_fired_total.labels(severity="HIGH").inc()
            log.info(
                "convergence.signal_fired",
                signal_id=signal_id,
                cluster_a=cluster_a_id,
                cluster_b=row["cluster_b_id"],
                similarity=round(similarity, 4),
            )
            fired += 1

    return fired
