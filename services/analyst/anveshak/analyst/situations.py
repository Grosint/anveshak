"""Situation Binding - join a Topic's Narrative Clusters into Situations (#60).

A Situation is one developing story inside a Topic. Clusters telling one story
in different registers sit too far apart for any similarity threshold to join,
so binding runs on the identifiers their items share instead, weighted by
type. See ADR 0008.

A cluster's identifiers are those extracted from its member content items.
Two clusters bind when their shared identifiers score at or above
settings.situation_binding_threshold, and binding is transitive: A-B and B-C
make one Situation even when A and C share nothing.

Identity is stored and content is derived. This module writes only the
Situation row and its membership; every figure an analyst reads is computed
by the API at request time.

Scope of this pass: a Situation that already holds a cluster keeps it, and a
cluster already filed under one Situation is never moved to another. Clusters
leaving their Situation, archival of an emptied Situation, and the decline log
arrive with #61.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Mapping

import asyncpg
import structlog
from anveshak.models import Labels, Situation

from .settings import settings

log = structlog.get_logger(__name__)

# ---------------------------------------------------------------------------
# SQL
# ---------------------------------------------------------------------------

SQL_TOPIC_FOR_BINDING = """
    SELECT org_id, labels FROM topics WHERE id = $1
"""

SQL_ACTIVE_CLUSTERS = """
    SELECT id FROM narrative_clusters
    WHERE topic_id = $1 AND archived_at IS NULL
    ORDER BY created_at, id
"""

# lower() because the same handle or UPI ID arrives in more than one case,
# and both are case-insensitive on the platforms that issue them. The quality
# gate matches clustering's, so an item too poor to cluster cannot bind.
SQL_CLUSTER_IDENTIFIERS = """
    SELECT DISTINCT ci.narrative_cluster_id AS cluster_id,
           ee.entity_type,
           lower(ee.entity_text) AS entity_text
    FROM narrative_clusters nc
    JOIN content_items ci ON ci.narrative_cluster_id = nc.id
    JOIN extracted_entities ee ON ee.content_item_id = ci.id
    WHERE nc.topic_id = $1
      AND nc.archived_at IS NULL
      AND ee.entity_type = ANY($2::text[])
      AND COALESCE(ci.content_quality, 'good') != 'low_quality'
"""

SQL_ACTIVE_MEMBERSHIP = """
    SELECT sc.situation_id, sc.cluster_id
    FROM situation_clusters sc
    JOIN situations s ON s.id = sc.situation_id
    WHERE s.topic_id = $1 AND s.archived_at IS NULL
    ORDER BY s.created_at, s.id
"""

# Two binding passes on one Topic would each see the other's Situations as
# absent and create duplicates. The lock serialises them per Topic.
SQL_LOCK_TOPIC = """
    SELECT pg_advisory_xact_lock(hashtext('situation_binding:' || $1))
"""

SQL_INSERT_SITUATION = """
    INSERT INTO situations (id, org_id, topic_id, created_at, updated_at, labels)
    VALUES ($1, $2, $3, $4, $4, $5::jsonb)
"""

# Callers pass only clusters unfiled or already filed here. The WHERE is the
# backstop: a cluster filed under another Situation is never moved by this
# statement, because moving it is #61's decision, not this one's.
SQL_UPSERT_MEMBER = """
    INSERT INTO situation_clusters (situation_id, cluster_id, binding_score, bound_at)
    VALUES ($1, $2, $3, $4)
    ON CONFLICT (cluster_id) DO UPDATE
        SET binding_score = EXCLUDED.binding_score
        WHERE situation_clusters.situation_id = EXCLUDED.situation_id
"""

SQL_TOUCH_SITUATION = """
    UPDATE situations SET updated_at = $2 WHERE id = $1
"""


# ---------------------------------------------------------------------------
# Scoring and grouping, pure
# ---------------------------------------------------------------------------

Identifier = tuple[str, str]  # (entity_type, entity_text)


@dataclass(frozen=True)
class BoundGroup:
    """Clusters that tell one story, and the score that admitted each.

    A score is None for a cluster that bound to nothing, which stands as a
    Situation of one.
    """

    cluster_ids: tuple[str, ...]
    binding_scores: Mapping[str, float | None]


def score_pairs(
    identifiers: Mapping[str, set[Identifier]],
    weights: Mapping[str, float],
) -> dict[tuple[str, str], float]:
    """Score every cluster pair that shares at least one identifier.

    Each shared identifier type contributes its weight once, however many
    values of that type the pair shares. A type absent from weights scores 0.
    """
    holders: dict[Identifier, list[str]] = defaultdict(list)
    for cluster_id in sorted(identifiers):
        for identifier in identifiers[cluster_id]:
            holders[identifier].append(cluster_id)

    shared_types: dict[tuple[str, str], set[str]] = defaultdict(set)
    for (entity_type, _), cluster_ids in holders.items():
        for i, a in enumerate(cluster_ids):
            for b in cluster_ids[i + 1 :]:
                shared_types[(a, b)].add(entity_type)

    return {
        pair: sum(weights.get(entity_type, 0.0) for entity_type in types)
        for pair, types in shared_types.items()
    }


def group_clusters(
    cluster_ids: list[str],
    pair_scores: Mapping[tuple[str, str], float],
    threshold: float,
) -> list[BoundGroup]:
    """Join clusters into groups over every pair scoring at the threshold.

    Groups come back in the order of their earliest cluster in cluster_ids,
    so the same input always produces the same output.
    """
    parent = {cluster_id: cluster_id for cluster_id in cluster_ids}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    best: dict[str, float] = {}
    for (a, b), score in pair_scores.items():
        if score < threshold or a not in parent or b not in parent:
            continue
        parent[find(a)] = find(b)
        best[a] = max(best.get(a, score), score)
        best[b] = max(best.get(b, score), score)

    members: dict[str, list[str]] = defaultdict(list)
    for cluster_id in cluster_ids:
        members[find(cluster_id)].append(cluster_id)

    return [
        BoundGroup(
            cluster_ids=tuple(group),
            binding_scores={c: best.get(c) for c in group},
        )
        for group in members.values()
    ]


def assign_situations(
    groups: list[BoundGroup],
    membership: Mapping[str, str],
) -> list[tuple[str | None, BoundGroup]]:
    """Pair each group with the existing Situation it continues, if any.

    A group continues the Situation holding most of its clusters. Each
    Situation is continued by one group at most, so a group whose Situation
    another group already claimed starts a new one. None means new.
    """
    claimed: set[str] = set()
    assigned: list[tuple[str | None, BoundGroup]] = []
    for group in groups:
        overlap: dict[str, int] = defaultdict(int)
        for cluster_id in group.cluster_ids:
            situation_id = membership.get(cluster_id)
            if situation_id is not None and situation_id not in claimed:
                overlap[situation_id] += 1
        if overlap:
            # max() keeps the first of equals, and overlap is filled in group
            # order, so ties resolve the same way every pass.
            chosen = max(overlap, key=lambda s: overlap[s])
            claimed.add(chosen)
            assigned.append((chosen, group))
        else:
            assigned.append((None, group))
    return assigned


# ---------------------------------------------------------------------------
# Binding pass
# ---------------------------------------------------------------------------


def _situation_labels(topic_id: str, topic_labels: Any) -> Labels:
    """A Situation inherits its Topic's classification, never a lower one."""
    if isinstance(topic_labels, str):
        topic_labels = json.loads(topic_labels)
    inherited = {
        key: value
        for key, value in (topic_labels or {}).items()
        if key in ("classification", "owner_org")
    }
    return Labels(**inherited, topic_id=topic_id)


async def bind_situations(
    pool: asyncpg.Pool,
    topic_id: str,
    *,
    reference_time: datetime | None = None,
) -> list[str]:
    """Bind a Topic's active clusters into Situations. Returns their ids.

    reference_time is a Replay stage's clock, used to date the rows this pass
    writes. Omitted on every live pass. See ADR 0003.
    """
    now = reference_time or datetime.now(UTC)
    weights = settings.situation_binding_weights
    threshold = settings.situation_binding_threshold

    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(SQL_LOCK_TOPIC, topic_id)

            topic = await conn.fetchrow(SQL_TOPIC_FOR_BINDING, topic_id)
            if topic is None:
                log.info("situations.bind.skipped", topic_id=topic_id, reason="topic not found")
                return []

            cluster_ids = [r["id"] for r in await conn.fetch(SQL_ACTIVE_CLUSTERS, topic_id)]
            if not cluster_ids:
                log.info("situations.bind.skipped", topic_id=topic_id, reason="no active clusters")
                return []

            identifiers: dict[str, set[Identifier]] = defaultdict(set)
            for row in await conn.fetch(SQL_CLUSTER_IDENTIFIERS, topic_id, list(weights)):
                identifiers[row["cluster_id"]].add((row["entity_type"], row["entity_text"]))

            membership = {
                r["cluster_id"]: r["situation_id"]
                for r in await conn.fetch(SQL_ACTIVE_MEMBERSHIP, topic_id)
            }

            groups = group_clusters(cluster_ids, score_pairs(identifiers, weights), threshold)
            labels = _situation_labels(topic_id, topic["labels"])

            situation_ids: list[str] = []
            created = 0
            for situation_id, group in assign_situations(groups, membership):
                # A cluster already filed under another Situation stays there,
                # so a group made only of such clusters has nothing to write.
                # Creating a Situation for it would leave one with no members.
                filed_here = [
                    c for c in group.cluster_ids if membership.get(c) in (None, situation_id)
                ]
                if not filed_here:
                    continue
                if situation_id is None:
                    situation = Situation(
                        org_id=topic["org_id"],
                        topic_id=topic_id,
                        created_at=now,
                        updated_at=now,
                        labels=labels,
                    )
                    situation_id = situation.id
                    await conn.execute(
                        SQL_INSERT_SITUATION,
                        situation.id,
                        situation.org_id,
                        situation.topic_id,
                        situation.created_at,
                        situation.labels.model_dump_json(),
                    )
                    created += 1
                else:
                    await conn.execute(SQL_TOUCH_SITUATION, situation_id, now)
                for cluster_id in filed_here:
                    await conn.execute(
                        SQL_UPSERT_MEMBER,
                        situation_id,
                        cluster_id,
                        group.binding_scores[cluster_id],
                        now,
                    )
                situation_ids.append(situation_id)

    log.info(
        "situations.bind.done",
        topic_id=topic_id,
        clusters=len(cluster_ids),
        situations=len(situation_ids),
        created=created,
        threshold=threshold,
    )
    return situation_ids
