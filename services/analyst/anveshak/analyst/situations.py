"""Situation Binding - join a Topic's Narrative Clusters into Situations (#60, #61).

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

Membership is recomputed every pass (#61). A Situation keeps the largest part
of its clusters that still bind together, and its id with them. A cluster no
longer bound to that part leaves, and is filed like an unfiled one: into the
Situation leading the group it now binds into, or into a new Situation when no
Situation leads that group. A Situation whose clusters have all been archived
is archived rather than deleted, so its id still resolves for anything that
references it, and its membership rows stay as the record of what it held.

Splitting and merging whole Situations, with what that means for a name, is
deliberately not designed yet (ADR 0008). So two Situations whose clusters
come to bind each other stay two, and a departing cluster only ever joins a
Situation or starts one; it never carries a Situation's identity with it.

A candidate pair, two clusters sharing an identifier, that scores below the
threshold and ends up in different Situations is logged at INFO with its
score, so an unexpected split can be traced to the identifiers behind it.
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

# An archived cluster stays filed as the record of what its Situation held,
# but takes no part in deciding where anything goes.
SQL_ACTIVE_MEMBERSHIP = """
    SELECT sc.situation_id, sc.cluster_id
    FROM situation_clusters sc
    JOIN situations s ON s.id = sc.situation_id
    JOIN narrative_clusters nc ON nc.id = sc.cluster_id AND nc.archived_at IS NULL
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

# A cluster belongs to one Situation, so filing it here moves it from any
# other. bound_at is when it joined this Situation, so it changes only on a
# move, while the score is refreshed every pass.
SQL_UPSERT_MEMBER = """
    INSERT INTO situation_clusters (situation_id, cluster_id, binding_score, bound_at)
    VALUES ($1, $2, $3, $4)
    ON CONFLICT (cluster_id) DO UPDATE
        SET situation_id = EXCLUDED.situation_id,
            binding_score = EXCLUDED.binding_score,
            bound_at = CASE
                WHEN situation_clusters.situation_id = EXCLUDED.situation_id
                THEN situation_clusters.bound_at
                ELSE EXCLUDED.bound_at
            END
"""

# archived_at is set once, so it records when the story fell away.
SQL_ARCHIVE_EMPTIED = """
    UPDATE situations s
    SET archived_at = $2, updated_at = $2
    WHERE s.topic_id = $1
      AND s.archived_at IS NULL
      AND NOT EXISTS (
          SELECT 1
          FROM situation_clusters sc
          JOIN narrative_clusters nc
            ON nc.id = sc.cluster_id AND nc.archived_at IS NULL
          WHERE sc.situation_id = s.id
      )
    RETURNING s.id
"""

SQL_TOUCH_SITUATION = """
    UPDATE situations SET updated_at = $2 WHERE id = $1
"""


# ---------------------------------------------------------------------------
# Scoring and grouping, pure
# ---------------------------------------------------------------------------

Identifier = tuple[str, str]  # (entity_type, entity_text)
ClusterPair = tuple[str, str]


@dataclass(frozen=True)
class PairScore:
    """What two clusters share, and what it is worth."""

    score: float
    shared_types: tuple[str, ...]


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
) -> dict[ClusterPair, PairScore]:
    """Score every cluster pair that shares at least one identifier.

    Each shared identifier type contributes its weight once, however many
    values of that type the pair shares. A type absent from weights scores 0.
    """
    holders: dict[Identifier, list[str]] = defaultdict(list)
    for cluster_id in sorted(identifiers):
        for identifier in identifiers[cluster_id]:
            holders[identifier].append(cluster_id)

    shared_types: dict[ClusterPair, set[str]] = defaultdict(set)
    for (entity_type, _), cluster_ids in holders.items():
        for i, a in enumerate(cluster_ids):
            for b in cluster_ids[i + 1 :]:
                shared_types[(a, b)].add(entity_type)

    return {
        pair: PairScore(
            score=sum(weights.get(entity_type, 0.0) for entity_type in types),
            shared_types=tuple(sorted(types)),
        )
        for pair, types in shared_types.items()
    }


def group_clusters(
    cluster_ids: list[str],
    pair_scores: Mapping[ClusterPair, PairScore],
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
    for (a, b), pair_score in pair_scores.items():
        score = pair_score.score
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


def declined_pairs(
    pair_scores: Mapping[ClusterPair, PairScore],
    groups: list[BoundGroup],
    threshold: float,
) -> list[tuple[ClusterPair, PairScore]]:
    """Candidate pairs below the threshold that end up in different groups.

    A pair below the threshold whose clusters join through a third is not a
    split, so it is not reported. Sorted, so the log reads the same each pass.
    """
    group_of = {c: i for i, group in enumerate(groups) for c in group.cluster_ids}
    return sorted(
        (pair, pair_score)
        for pair, pair_score in pair_scores.items()
        if pair_score.score < threshold
        and pair[0] in group_of
        and pair[1] in group_of
        and group_of[pair[0]] != group_of[pair[1]]
    )


@dataclass(frozen=True)
class Filing:
    """Clusters to file under one Situation. situation_id None means new."""

    situation_id: str | None
    cluster_ids: tuple[str, ...]


def assign_situations(
    groups: list[BoundGroup],
    membership: Mapping[str, str],
) -> list[Filing]:
    """Decide which Situation each cluster is filed under this pass.

    Each Situation keeps the largest part of its clusters that fall in one
    group; a tie goes to the earlier group. Its other clusters leave and are
    filed with the unfiled ones: into the Situation keeping the largest part
    of their group, or into a new Situation when no Situation keeps a part
    there. Situations keeping parts of the same group stay separate, because
    merging whole Situations is not designed (ADR 0008).

    The same input always produces the same output.
    """
    parts: dict[str, dict[int, list[str]]] = defaultdict(lambda: defaultdict(list))
    for g, group in enumerate(groups):
        for cluster_id in group.cluster_ids:
            situation_id = membership.get(cluster_id)
            if situation_id is not None:
                parts[situation_id][g].append(cluster_id)

    kept: dict[int, list[tuple[str, list[str]]]] = defaultdict(list)
    staying: set[str] = set()
    for situation_id, by_group in parts.items():
        g = max(by_group, key=lambda i: (len(by_group[i]), -i))
        kept[g].append((situation_id, by_group[g]))
        staying.update(by_group[g])

    filings: list[Filing] = []
    for g, group in enumerate(groups):
        joining = [c for c in group.cluster_ids if c not in staying]
        # Largest kept part first, then the one whose first cluster comes
        # first in the group, so the lead is stable across passes.
        held = sorted(kept[g], key=lambda k: (-len(k[1]), group.cluster_ids.index(k[1][0])))
        if not held:
            if joining:
                filings.append(Filing(situation_id=None, cluster_ids=tuple(joining)))
            continue
        for i, (situation_id, members) in enumerate(held):
            filed = set(members) | (set(joining) if i == 0 else set())
            filings.append(
                Filing(
                    situation_id=situation_id,
                    cluster_ids=tuple(c for c in group.cluster_ids if c in filed),
                )
            )
    return filings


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
                # Not a skip: a Situation whose clusters have all since been
                # archived must still be archived by this pass.
                log.info(
                    "situations.bind.no_active_clusters",
                    topic_id=topic_id,
                    reason="every cluster archived or none yet",
                )

            identifiers: dict[str, set[Identifier]] = defaultdict(set)
            for row in await conn.fetch(SQL_CLUSTER_IDENTIFIERS, topic_id, list(weights)):
                identifiers[row["cluster_id"]].add((row["entity_type"], row["entity_text"]))

            membership = {
                r["cluster_id"]: r["situation_id"]
                for r in await conn.fetch(SQL_ACTIVE_MEMBERSHIP, topic_id)
            }

            pair_scores = score_pairs(identifiers, weights)
            groups = group_clusters(cluster_ids, pair_scores, threshold)
            for (a, b), pair_score in declined_pairs(pair_scores, groups, threshold):
                log.info(
                    "situations.bind.declined",
                    topic_id=topic_id,
                    cluster_a=a,
                    cluster_b=b,
                    score=pair_score.score,
                    threshold=threshold,
                    shared_types=list(pair_score.shared_types),
                    reason="score below threshold",
                )
            labels = _situation_labels(topic_id, topic["labels"])

            scores = {c: score for group in groups for c, score in group.binding_scores.items()}
            situation_ids: list[str] = []
            created = 0
            moved = 0
            for filing in assign_situations(groups, membership):
                situation_id = filing.situation_id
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
                for cluster_id in filing.cluster_ids:
                    previous = membership.get(cluster_id)
                    if previous is not None and previous != situation_id:
                        moved += 1
                        log.info(
                            "situations.bind.cluster_left",
                            topic_id=topic_id,
                            cluster_id=cluster_id,
                            left_situation_id=previous,
                            joined_situation_id=situation_id,
                            joined_binding_score=scores[cluster_id],
                            threshold=threshold,
                        )
                    await conn.execute(
                        SQL_UPSERT_MEMBER,
                        situation_id,
                        cluster_id,
                        scores[cluster_id],
                        now,
                    )
                situation_ids.append(situation_id)

            archived = [r["id"] for r in await conn.fetch(SQL_ARCHIVE_EMPTIED, topic_id, now)]
            for situation_id in archived:
                log.info(
                    "situations.bind.archived",
                    topic_id=topic_id,
                    situation_id=situation_id,
                    reason="every member cluster archived",
                )

    log.info(
        "situations.bind.done",
        topic_id=topic_id,
        clusters=len(cluster_ids),
        situations=len(situation_ids),
        created=created,
        moved=moved,
        archived=len(archived),
        threshold=threshold,
    )
    return situation_ids
