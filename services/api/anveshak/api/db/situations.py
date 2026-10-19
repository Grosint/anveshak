"""Situation queries - issues #60, #62. See ADR 0008.

Every figure here is computed from the member clusters on read, never stored,
so a Situation can never disagree with the rows beneath it.

org_id is keyword-only on every function and appears in every SQL constant,
on the Situation and again on the Topic and content it reaches.
"""

from __future__ import annotations

from typing import Any

from anveshak.db import DBConnection

# Pooled independent source count is distinct sources across the union of
# member clusters' items, counted rather than summed, by the same rule as a
# cluster's own count: low-quality items are excluded, and of a near-duplicate
# pair inside the union only the canonical 'a' side counts, so a copy carried
# by a second source does not read as independent confirmation.
#
# An archived cluster has left the story, so neither it nor its items count,
# and a Situation with no live cluster left is not listed. The member
# clusters come back as drill-down detail, oldest first.
SQL_LIST_SITUATIONS = """
    WITH members AS (
        SELECT s.id AS situation_id,
               nc.id AS cluster_id,
               ci.id AS item_id,
               ci.source_id
        FROM situations s
        JOIN topics t ON t.id = s.topic_id AND t.org_id = $2
        JOIN situation_clusters sc ON sc.situation_id = s.id
        JOIN narrative_clusters nc
          ON nc.id = sc.cluster_id AND nc.archived_at IS NULL
        LEFT JOIN content_items ci
               ON ci.narrative_cluster_id = nc.id
              AND ci.org_id = $2
              AND (ci.content_quality IS NULL OR ci.content_quality != 'low_quality')
        WHERE s.topic_id = $1
          AND s.org_id = $2
          AND s.archived_at IS NULL
    ),
    independent AS (
        SELECT m.situation_id, m.source_id
        FROM members m
        WHERE m.item_id IS NOT NULL
          AND NOT EXISTS (
              SELECT 1
              FROM near_duplicates nd
              JOIN members canonical
                ON canonical.item_id = nd.content_item_a_id
               AND canonical.situation_id = m.situation_id
              WHERE nd.content_item_b_id = m.item_id
          )
    )
    SELECT s.id,
           s.topic_id,
           s.name,
           s.named_at,
           s.name_history::text AS name_history,
           s.created_at,
           s.labels,
           COUNT(DISTINCT m.cluster_id) AS cluster_count,
           (SELECT COUNT(DISTINCT i.source_id)
              FROM independent i
             WHERE i.situation_id = s.id) AS independent_source_count,
           (SELECT json_agg(json_build_object('id', nc.id, 'label', nc.label)
                            ORDER BY nc.created_at, nc.id)
              FROM situation_clusters sc
              JOIN narrative_clusters nc
                ON nc.id = sc.cluster_id AND nc.archived_at IS NULL
             WHERE sc.situation_id = s.id) AS narratives
    FROM situations s
    JOIN members m ON m.situation_id = s.id
    WHERE s.org_id = $2
    GROUP BY s.id
    ORDER BY independent_source_count DESC, s.created_at, s.id
"""


async def list_situations(
    conn: DBConnection,
    topic_id: str,
    *,
    org_id: str,
) -> list[dict[str, Any]]:
    """A Topic's live Situations, broadest first."""
    rows = await conn.fetch(SQL_LIST_SITUATIONS, topic_id, org_id)
    return [dict(r) for r in rows]


# A Situation is reached by its own UUID here, so the Topic and organisation
# are both checked on the row, not only on the route.
SQL_GET_LIVE_SITUATION = """
    SELECT s.id
    FROM situations s
    JOIN topics t ON t.id = s.topic_id AND t.org_id = $3
    WHERE s.id = $1
      AND s.topic_id = $2
      AND s.org_id = $3
      AND s.archived_at IS NULL
"""


async def live_situation_exists(
    conn: DBConnection,
    situation_id: str,
    topic_id: str,
    *,
    org_id: str,
) -> bool:
    """Whether the Situation is live, in this Topic, and in this organisation."""
    return await conn.fetchval(SQL_GET_LIVE_SITUATION, situation_id, topic_id, org_id) is not None
