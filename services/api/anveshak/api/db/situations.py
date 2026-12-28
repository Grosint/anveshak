"""Situation queries - issues #60, #62, #63, #64, #65. See ADR 0008.

Every figure here is computed from the member clusters on read, never stored,
so a Situation can never disagree with the rows beneath it.

org_id is keyword-only on every function and appears in every SQL constant,
on the Situation and again on the Topic and content it reaches.
"""

from __future__ import annotations

from datetime import datetime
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
#
# unacknowledged_signal_count is the signals on live member clusters still in
# status new, the same signals the timeline reads, dated or not (#64).
#
# $3 narrows the list to one Situation for the detail route, so the detail
# header and the list row can never count by different rules.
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
          AND ($3::text IS NULL OR s.id = $3)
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
           (SELECT COUNT(*)
              FROM situation_clusters sc
              JOIN narrative_clusters nc
                ON nc.id = sc.cluster_id AND nc.archived_at IS NULL
              JOIN signals sg
                ON sg.cluster_id = nc.id AND sg.topic_id = s.topic_id
             WHERE sc.situation_id = s.id
               AND sg.status = 'new') AS unacknowledged_signal_count,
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
    rows = await conn.fetch(SQL_LIST_SITUATIONS, topic_id, org_id, None)
    return [dict(r) for r in rows]


async def get_situation(
    conn: DBConnection,
    situation_id: str,
    topic_id: str,
    *,
    org_id: str,
) -> dict[str, Any] | None:
    """One live Situation of this Topic and organisation, as the list shows it."""
    row = await conn.fetchrow(SQL_LIST_SITUATIONS, topic_id, org_id, situation_id)
    return dict(row) if row is not None else None


# A Situation is reached by its own UUID here, so the Topic and organisation
# are both checked on the row, not only on the route.
SQL_GET_LIVE_SITUATION = """
    SELECT s.id, s.topic_id, s.name, s.labels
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
    return await live_situation_labels(conn, situation_id, topic_id, org_id=org_id) is not None


async def live_situation_labels(
    conn: DBConnection,
    situation_id: str,
    topic_id: str,
    *,
    org_id: str,
) -> Any:
    """The labels of a live Situation in this Topic and organisation, else None."""
    row = await get_live_situation(conn, situation_id, topic_id, org_id=org_id)
    return row["labels"] if row is not None else None


async def get_live_situation(
    conn: DBConnection,
    situation_id: str,
    topic_id: str,
    *,
    org_id: str,
) -> dict[str, Any] | None:
    """A live Situation of this Topic and organisation, with its name and labels."""
    row = await conn.fetchrow(SQL_GET_LIVE_SITUATION, situation_id, topic_id, org_id)
    return dict(row) if row is not None else None


# ---------------------------------------------------------------------------
# The dated arc - issue #63
# ---------------------------------------------------------------------------

# Every query below reads the same members: the live clusters of live
# Situations, in this Topic and organisation. $1 Situation, $2 Topic,
# $3 organisation, unlike the list's $1 Topic, $2 organisation. $1 is NULL
# only for the timeline and activity, which the list reads for every
# Situation of the Topic at once to derive each one's phase (#64).
_SQL_MEMBER_CLUSTERS = """
    WITH member_clusters AS (
        SELECT s.id AS situation_id, nc.id
        FROM situations s
        JOIN topics t ON t.id = s.topic_id AND t.org_id = $3
        JOIN situation_clusters sc ON sc.situation_id = s.id
        JOIN narrative_clusters nc
          ON nc.id = sc.cluster_id
         AND nc.topic_id = s.topic_id
         AND nc.archived_at IS NULL
        WHERE ($1::text IS NULL OR s.id = $1)
          AND s.topic_id = $2
          AND s.org_id = $3
          AND s.archived_at IS NULL
    )
"""

# A Situation's signals and the content items behind each, shared by the
# timeline, its footnote and its drill-down, so an entry's date and its
# listed evidence come from one rule. $4 narrows to one signal, or is NULL.
#
# A signal's evidence is the items it names, when it names them: a
# mobilisation call lists its content_item_ids, a template match its single
# content_item_id. A convergence names none, so its evidence is what its
# cluster holds that was published by the Reference Time the pass ran at.
# That bound selects evidence and never dates it, so a convergence re-fired
# months later on the same items still lands on the date those items were
# published. Captured Time cannot bound it, because a Replay captures a whole
# Backfill on one day, after every pass it replays.
#
# Membership is read as it is now, not as it was when the signal fired, since
# no history of it is kept. An item that joined the cluster later but was
# published before the pass counts as evidence. It can only move an entry
# earlier than the pass, never past it, so no entry ever lands after the
# evidence a pass could have seen.
#
# Only signals on a live member cluster belong to the Situation. Low-quality
# items are never evidence, the same gate clustering applies.
_SQL_SITUATION_EVIDENCE = (
    _SQL_MEMBER_CLUSTERS
    + """
    , situation_signals AS (
        SELECT mc.situation_id, sg.id, sg.signal_type, sg.description,
               sg.cluster_id, sg.evidence, sg.created_at
        FROM signals sg
        JOIN member_clusters mc ON mc.id = sg.cluster_id
        WHERE sg.topic_id = $2
          AND ($4::text IS NULL OR sg.id = $4)
    ),
    evidence AS (
        SELECT sg.id AS signal_id, ci.id AS item_id
        FROM situation_signals sg
        CROSS JOIN LATERAL jsonb_array_elements_text(sg.evidence->'content_item_ids') named(id)
        JOIN content_items ci ON ci.id = named.id
        WHERE jsonb_typeof(sg.evidence->'content_item_ids') = 'array'
          AND ci.org_id = $3
          AND COALESCE(ci.content_quality, 'good') != 'low_quality'
        UNION
        SELECT sg.id, ci.id
        FROM situation_signals sg
        JOIN content_items ci ON ci.id = sg.evidence->>'content_item_id'
        WHERE jsonb_typeof(sg.evidence->'content_item_ids') IS DISTINCT FROM 'array'
          AND ci.org_id = $3
          AND COALESCE(ci.content_quality, 'good') != 'low_quality'
        UNION
        SELECT sg.id, ci.id
        FROM situation_signals sg
        JOIN content_items ci
          ON ci.narrative_cluster_id = sg.cluster_id
         AND ci.published_at <= sg.created_at
        WHERE jsonb_typeof(sg.evidence->'content_item_ids') IS DISTINCT FROM 'array'
          AND NOT (sg.evidence ? 'content_item_id')
          AND ci.org_id = $3
          AND COALESCE(ci.content_quality, 'good') != 'low_quality'
    )
"""  # nosec B608 - constant concatenation, every value is a bind param
)

# Each signal at the latest Publication Time among its evidence. A signal with
# no dated evidence comes back with published_at NULL, for the caller to count
# rather than drop. Signals sharing a date keep the order detection fired
# them in; created_at orders a tie and is never read as a date.
#
# stated_date is the date a mobilisation call extracted from what it quotes,
# as text, or NULL. For a call, earliest_published_at is then the earliest
# Publication Time of an item stating that date, which Warning Time runs
# from (#64).
SQL_SITUATION_TIMELINE = (
    _SQL_SITUATION_EVIDENCE
    + """
    SELECT sg.situation_id,
           sg.id AS signal_id,
           sg.signal_type,
           sg.description,
           sg.cluster_id,
           sg.evidence->>'extracted_date' AS stated_date,
           MAX(ci.published_at) AS published_at,
           MIN(ci.published_at) AS earliest_published_at,
           COUNT(ci.published_at) AS evidence_item_count
    FROM situation_signals sg
    LEFT JOIN evidence e ON e.signal_id = sg.id
    LEFT JOIN content_items ci ON ci.id = e.item_id
    GROUP BY sg.situation_id, sg.id, sg.signal_type, sg.description,
             sg.cluster_id, sg.evidence, sg.created_at
    ORDER BY MAX(ci.published_at) NULLS LAST, sg.created_at, sg.id
"""  # nosec B608 - constant concatenation, every value is a bind param
)

# The UTC days on which member content was published, up to the Reference
# Time ($4), quality gated as clustering is. With the timeline's dates, this
# is all the activity a Situation Phase is derived from (#64).
SQL_SITUATION_ACTIVITY_DAYS = (
    _SQL_MEMBER_CLUSTERS
    + """
    SELECT DISTINCT mc.situation_id,
           (ci.published_at AT TIME ZONE 'UTC')::date AS day
    FROM member_clusters mc
    JOIN content_items ci ON ci.narrative_cluster_id = mc.id
    WHERE ci.org_id = $3
      AND ci.published_at IS NOT NULL
      AND ci.published_at <= $4
      AND COALESCE(ci.content_quality, 'good') != 'low_quality'
    ORDER BY mc.situation_id, day
"""  # nosec B608 - constant concatenation, every value is a bind param
)

# The footnote: items of the Situation that cannot be placed on a timeline.
# Its member items, and any item a signal names as evidence, which can sit
# outside the member clusters.
SQL_SITUATION_UNDATED_ITEMS = (
    _SQL_SITUATION_EVIDENCE
    + """
    SELECT COUNT(*)
    FROM (
        SELECT ci.id
        FROM member_clusters mc
        JOIN content_items ci ON ci.narrative_cluster_id = mc.id
        WHERE ci.org_id = $3
          AND COALESCE(ci.content_quality, 'good') != 'low_quality'
          AND ci.published_at IS NULL
        UNION
        SELECT ci.id
        FROM evidence e
        JOIN content_items ci ON ci.id = e.item_id
        WHERE ci.published_at IS NULL
    ) undated
"""  # nosec B608 - constant concatenation, every value is a bind param
)

# The items behind one entry, dated ones first and oldest first, then by
# source. Sources are global, so the organisation is checked on the item.
SQL_SITUATION_SIGNAL_EVIDENCE = (
    _SQL_SITUATION_EVIDENCE
    + """
    SELECT sg.signal_type,
           ci.id,
           ci.title,
           ci.url,
           ci.published_at,
           so.id AS source_id,
           so.name AS source_name,
           so.platform,
           so.credibility_score AS source_credibility
    FROM situation_signals sg
    LEFT JOIN evidence e ON e.signal_id = sg.id
    LEFT JOIN content_items ci ON ci.id = e.item_id
    LEFT JOIN sources so ON so.id = ci.source_id
    ORDER BY ci.published_at NULLS LAST, so.name, ci.id
"""  # nosec B608 - constant concatenation, every value is a bind param
)

# Identifiers carried by two or more live member clusters, the same way
# binding reads them: case folded, quality gated, of a type that has a weight.
# $4 is the weighted types.
SQL_SITUATION_BINDING_IDENTIFIERS = (
    _SQL_MEMBER_CLUSTERS
    + """
    SELECT ee.entity_type,
           MIN(ee.entity_text) AS entity_text,
           COUNT(DISTINCT mc.id) AS cluster_count
    FROM member_clusters mc
    JOIN content_items ci ON ci.narrative_cluster_id = mc.id
    JOIN extracted_entities ee ON ee.content_item_id = ci.id
    WHERE ci.org_id = $3
      AND ee.entity_type = ANY($4::text[])
      AND COALESCE(ci.content_quality, 'good') != 'low_quality'
    GROUP BY ee.entity_type, lower(ee.entity_text)
    HAVING COUNT(DISTINCT mc.id) >= 2
"""  # nosec B608 - constant concatenation, every value is a bind param
)


async def list_timeline(
    conn: DBConnection,
    situation_id: str | None,
    topic_id: str,
    *,
    org_id: str,
) -> list[dict[str, Any]]:
    """Every signal of the Situation, dated by its evidence, undated last.

    With situation_id None, the signals of every live Situation in the
    Topic, each row carrying its situation_id.
    """
    rows = await conn.fetch(SQL_SITUATION_TIMELINE, situation_id, topic_id, org_id, None)
    return [dict(r) for r in rows]


async def list_activity_days(
    conn: DBConnection,
    situation_id: str | None,
    topic_id: str,
    *,
    org_id: str,
    reference_time: datetime,
) -> list[dict[str, Any]]:
    """The UTC days member content was published on, up to reference_time.

    With situation_id None, for every live Situation in the Topic.
    """
    rows = await conn.fetch(
        SQL_SITUATION_ACTIVITY_DAYS, situation_id, topic_id, org_id, reference_time
    )
    return [dict(r) for r in rows]


async def count_undated_items(
    conn: DBConnection,
    situation_id: str,
    topic_id: str,
    *,
    org_id: str,
) -> int:
    """The Situation's items with no Publication Time."""
    count: int | None = await conn.fetchval(
        SQL_SITUATION_UNDATED_ITEMS, situation_id, topic_id, org_id, None
    )
    # COUNT(*) is never NULL; the guard is for the driver's return type.
    return count or 0


async def list_signal_evidence(
    conn: DBConnection,
    situation_id: str,
    topic_id: str,
    signal_id: str,
    *,
    org_id: str,
) -> list[dict[str, Any]]:
    """The items behind one of the Situation's signals.

    Empty when the signal is not the Situation's. A signal of the Situation
    with no evidence comes back as one row whose item columns are NULL.
    """
    rows = await conn.fetch(
        SQL_SITUATION_SIGNAL_EVIDENCE, situation_id, topic_id, org_id, signal_id
    )
    return [dict(r) for r in rows]


async def list_binding_identifiers(
    conn: DBConnection,
    situation_id: str,
    topic_id: str,
    *,
    org_id: str,
    entity_types: list[str],
) -> list[dict[str, Any]]:
    """Identifiers of the given types shared by two or more member clusters."""
    rows = await conn.fetch(
        SQL_SITUATION_BINDING_IDENTIFIERS, situation_id, topic_id, org_id, entity_types
    )
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Promotion to a Case - issue #65
# ---------------------------------------------------------------------------

# A Case promoted from a Situation is linked to the Situation's signals: those
# on its live member clusters, the same signals its timeline reads, dated or
# not. $4 is the Case, $5 when they were linked and $6 by whom.
SQL_LINK_SITUATION_SIGNALS_TO_CASE = (
    _SQL_MEMBER_CLUSTERS
    + """
    INSERT INTO tracker_signals (tracker_id, signal_id, linked_at, linked_by)
    SELECT $4, sg.id, $5, $6
    FROM member_clusters mc
    JOIN signals sg ON sg.cluster_id = mc.id AND sg.topic_id = $2
    ON CONFLICT (tracker_id, signal_id) DO NOTHING
    RETURNING signal_id
"""  # nosec B608 - constant concatenation, every value is a bind param
)

# The Case starts with the Situation's member items as confirmed seed
# content, as a Case promoted from one cluster starts with that cluster's.
# Low-quality items are left out, the same gate clustering applies. An item
# with no Publication Time is still evidence, so it is seeded. $4 is the Case.
SQL_SEED_CASE_FROM_SITUATION = (
    _SQL_MEMBER_CLUSTERS
    + """
    INSERT INTO tracker_content_items (
        tracker_id, content_item_id, attached_by, status, attached_at
    )
    SELECT DISTINCT $4, ci.id, 'seed', 'confirmed', NOW()
    FROM member_clusters mc
    JOIN content_items ci ON ci.narrative_cluster_id = mc.id
    WHERE ci.org_id = $3
      AND COALESCE(ci.content_quality, 'good') != 'low_quality'
    ON CONFLICT (tracker_id, content_item_id) DO NOTHING
    RETURNING content_item_id
"""  # nosec B608 - constant concatenation, every value is a bind param
)


async def link_signals_to_case(
    conn: DBConnection,
    situation_id: str,
    topic_id: str,
    *,
    org_id: str,
    tracker_id: str,
    linked_at: datetime,
    linked_by: str,
) -> list[str]:
    """Link every signal of the Situation to the Case, returning their ids."""
    rows = await conn.fetch(
        SQL_LINK_SITUATION_SIGNALS_TO_CASE,
        situation_id,
        topic_id,
        org_id,
        tracker_id,
        linked_at,
        linked_by,
    )
    return [r["signal_id"] for r in rows]


async def seed_case_content(
    conn: DBConnection,
    situation_id: str,
    topic_id: str,
    *,
    org_id: str,
    tracker_id: str,
) -> int:
    """Attach the Situation's member items to the Case, returning how many."""
    rows = await conn.fetch(
        SQL_SEED_CASE_FROM_SITUATION, situation_id, topic_id, org_id, tracker_id
    )
    return len(rows)
