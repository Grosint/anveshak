"""Unlink the members of narrative clusters that two Leiden passes wrote into.

Why the collision happened is in `cluster_id_for_members` in
services/analyst/anveshak/analyst/clustering.py. Two kinds of damaged row are left:

- Overwritten: the row's stats describe the last community written into it,
  while every earlier community's members are still linked, so more members
  are linked than item_count says. Fewer linked members is not this damage:
  retention and low-quality marking unlink items without lowering item_count.
- Formed into an archived row: the upsert did not clear archived_at, so a
  community that landed on an archived ID stayed invisible to every reader.
  Staleness archival only archives a row not updated for
  cluster_archive_after_days, and a row's members are captured before it last
  updated. A member captured later than that cutoff was therefore linked
  after the row was archived. The label job also bumps updated_at, so
  updated_at cannot tell a Leiden write from a relabel.

For each such row this script unlinks the members and archives the row if it
is still live. Rows are never deleted, because signals and situation links
point at them. The analyst's clustering loop then clusters the unlinked items
under member-derived IDs, and a story that had already signalled may signal
once more under its new ID.

Before --apply, rebuild the analyst images with the fix, or the next pass
collides again, and stop analyse-scheduler, so no pass links items to a row
between the scan and the write.

Dry run by default. Idempotent: a repaired row has no members, so a second
run finds nothing.

    POSTGRES_URL=postgresql://... uv run python scripts/repair_cluster_id_collisions.py
    POSTGRES_URL=postgresql://... uv run python scripts/repair_cluster_id_collisions.py --apply
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from anveshak.analyst.settings import settings
from anveshak.db import create_db_pool

DamageReason = Literal["overwritten", "formed_into_archived_row"]

SQL_CLUSTERS_WITH_MEMBERS = """
    SELECT nc.id, nc.topic_id, nc.item_count, nc.independent_source_count,
           nc.archived_at,
           COUNT(ci.id)                 AS linked_count,
           COUNT(DISTINCT ci.source_id) AS linked_sources,
           MAX(ci.captured_at)          AS last_captured_at
    FROM narrative_clusters nc
    JOIN content_items ci ON ci.narrative_cluster_id = nc.id
    GROUP BY nc.id
    ORDER BY nc.topic_id, nc.id
"""

SQL_UNLINK_MEMBERS = """
    UPDATE content_items
    SET narrative_cluster_id = NULL, updated_at = NOW()
    WHERE narrative_cluster_id = ANY($1::text[])
"""

# archived_at is set only where it is still NULL, so a row archived earlier
# keeps the time it was archived.
SQL_ARCHIVE_IF_LIVE = """
    UPDATE narrative_clusters
    SET archived_at = NOW()
    WHERE id = ANY($1::text[]) AND archived_at IS NULL
"""


@dataclass(frozen=True)
class ClusterState:
    id: str
    topic_id: str
    item_count: int
    independent_source_count: int
    archived_at: datetime | None
    linked_count: int
    linked_sources: int
    last_captured_at: datetime


def damage_reason(cluster: ClusterState, archive_after: timedelta) -> DamageReason | None:
    """Return why an ID collision damaged this cluster row, or None if it did not.

    archive_after is the staleness archival age, cluster_archive_after_days.
    """
    if cluster.linked_count > cluster.item_count:
        return "overwritten"
    if (
        cluster.archived_at is not None
        and cluster.last_captured_at > cluster.archived_at - archive_after
    ):
        return "formed_into_archived_row"
    return None


async def repair(postgres_url: str, apply: bool) -> int:
    """Report the damaged cluster rows and, with apply, repair them one topic at a time."""
    archive_after = timedelta(days=settings.cluster_archive_after_days)
    pool = await create_db_pool(postgres_url, min_size=1, max_size=1)
    conn = await pool.acquire()
    try:
        rows = await conn.fetch(SQL_CLUSTERS_WITH_MEMBERS)
        damaged: dict[str, list[tuple[ClusterState, DamageReason]]] = defaultdict(list)
        for row in rows:
            cluster = ClusterState(**dict(row))
            reason = damage_reason(cluster, archive_after)
            if reason is not None:
                damaged[cluster.topic_id].append((cluster, reason))

        total = sum(len(v) for v in damaged.values())
        print(f"{len(rows)} clusters with members, {total} damaged, {len(damaged)} topics")
        for topic_id, clusters in damaged.items():
            print(f"topic {topic_id}")
            for cluster, reason in clusters:
                print(
                    f"  {cluster.id} {reason}: stored item_count={cluster.item_count} "
                    f"isc={cluster.independent_source_count}, linked={cluster.linked_count} "
                    f"from {cluster.linked_sources} sources, "
                    f"archived={cluster.archived_at is not None}"
                )

        if not apply:
            print("dry run, nothing changed; rerun with --apply to repair")
            return 0

        for topic_id, clusters in damaged.items():
            ids = [cluster.id for cluster, _ in clusters]
            async with conn.transaction():
                unlinked = await conn.execute(SQL_UNLINK_MEMBERS, ids)
                archived = await conn.execute(SQL_ARCHIVE_IF_LIVE, ids)
            print(
                f"topic {topic_id}: {unlinked.split()[-1]} items unlinked, "
                f"{archived.split()[-1]} live clusters archived"
            )
        return 0
    finally:
        await pool.release(conn)
        await pool.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument(
        "--apply", action="store_true", help="Write the repair; without it, only report"
    )
    args = parser.parse_args()
    postgres_url = os.environ.get("POSTGRES_URL")
    if not postgres_url:
        print("POSTGRES_URL must be set", file=sys.stderr)
        return 2
    return asyncio.run(repair(postgres_url, args.apply))


if __name__ == "__main__":
    sys.exit(main())
