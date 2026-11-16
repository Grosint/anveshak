"""Remove identifiers extracted from scraped ad links - issue #78.

Article pages carry ad widgets, and Crawl4AI renders each ad into clean_text
as a markdown link labelled "Sponsored". Before the extractor learned to skip
them, every ad URL became a URL_DOMAIN identifier, and on a topic fed by a
large publisher those led Key Identifiers. This deletes, from rows extracted
earlier, each identifier an item's ads carry and its story does not, then
recounts the identifier clusters those rows fed and drops any left empty.

Every deleted row is first written to a JSONL archive, so the run can be
audited and undone. A dry run does the same work inside a transaction it
rolls back, so its counts are the real run's counts.

Safe to rerun: an item with nothing left to remove is skipped.

Usage:
    POSTGRES_URL=... uv run python scripts/backfill_sponsored_identifiers.py
        --archive PATH [--dry-run] [--topic-id ID] [--batch-size N]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from dataclasses import dataclass
from typing import TextIO

import structlog
from anveshak.analyst.identifiers import IdentifierMatch, sponsored_only_identifiers
from anveshak.db import DBConnection, create_db_pool

log = structlog.get_logger(__name__)

# Keyset pagination on id, so each batch resumes where the last stopped and
# the whole run reads the table once. The LIKE is a cheap prefilter; the
# extractor's own pattern decides what is an ad.
SQL_CANDIDATES = """
    SELECT ci.id, ci.clean_text, s.platform
    FROM content_items ci
    LEFT JOIN sources s ON s.id = ci.source_id
    WHERE ci.id > $1
      AND ($2::text IS NULL OR ci.topic_id = $2)
      AND ci.clean_text LIKE '%Sponsored%](%'
    ORDER BY ci.id
    LIMIT $3
"""

SQL_DELETE_ENTITY = """
    DELETE FROM extracted_entities
    WHERE content_item_id = $1
      AND entity_type = $2
      AND entity_text = $3
    RETURNING id, content_item_id, entity_type, entity_text, confidence, language,
              created_at
"""

SQL_DELETE_CLUSTER_ITEM = """
    DELETE FROM identifier_cluster_items ici
    USING identifier_clusters ic
    WHERE ici.identifier_cluster_id = ic.id
      AND ici.content_item_id = $1
      AND ic.identifier_type = $2
      AND ic.identifier_value = $3
    RETURNING ici.identifier_cluster_id
"""

SQL_RECOUNT_CLUSTERS = """
    UPDATE identifier_clusters ic
    SET source_count = x.source_count,
        content_item_count = x.content_item_count
    FROM (
        SELECT identifier_cluster_id,
               COUNT(DISTINCT source_id) AS source_count,
               COUNT(*) AS content_item_count
        FROM identifier_cluster_items
        WHERE identifier_cluster_id = ANY($1::text[])
        GROUP BY identifier_cluster_id
    ) x
    WHERE ic.id = x.identifier_cluster_id
"""

SQL_DELETE_EMPTY_CLUSTERS = """
    DELETE FROM identifier_clusters ic
    WHERE ic.id = ANY($1::text[])
      AND NOT EXISTS (
          SELECT 1 FROM identifier_cluster_items ici
          WHERE ici.identifier_cluster_id = ic.id
      )
"""


@dataclass
class BackfillStats:
    items_scanned: int = 0
    items_changed: int = 0
    entities_deleted: int = 0
    clusters_touched: int = 0


async def backfill(
    conn: DBConnection,
    *,
    dry_run: bool,
    batch_size: int,
    archive: TextIO | None = None,
    topic_id: str | None = None,
) -> BackfillStats:
    """Delete ad-only identifiers from every candidate item, one item per transaction.

    Each deleted extracted_entities row is written to archive as one JSON line
    before its transaction commits. A dry run writes nothing anywhere.
    """
    stats = BackfillStats()
    last_id = ""
    while True:
        rows = await conn.fetch(SQL_CANDIDATES, last_id, topic_id, batch_size)
        if not rows:
            break
        last_id = rows[-1]["id"]
        for row in rows:
            stats.items_scanned += 1
            ads = sponsored_only_identifiers(row["clean_text"] or "", row["platform"] or "")
            if not ads:
                continue
            await _remove_ad_identifiers(conn, row["id"], ads, dry_run, archive, stats)
        log.info("backfill.batch_done", last_id=last_id, **vars(stats), dry_run=dry_run)
    log.info("backfill.complete", **vars(stats), dry_run=dry_run)
    return stats


async def _remove_ad_identifiers(
    conn: DBConnection,
    item_id: str,
    ads: list[IdentifierMatch],
    dry_run: bool,
    archive: TextIO | None,
    stats: BackfillStats,
) -> None:
    """Delete one item's ad identifiers and their cluster links, then recount clusters."""
    deleted: list[dict] = []
    clusters: set[str] = set()
    tx = conn.transaction()
    await tx.start()
    try:
        for m in ads:
            key = (item_id, m.identifier_type, m.normalized_value)
            deleted.extend(dict(r) for r in await conn.fetch(SQL_DELETE_ENTITY, *key))
            cluster_rows = await conn.fetch(SQL_DELETE_CLUSTER_ITEM, *key)
            clusters.update(r["identifier_cluster_id"] for r in cluster_rows)
        if clusters:
            await conn.execute(SQL_RECOUNT_CLUSTERS, list(clusters))
            await conn.execute(SQL_DELETE_EMPTY_CLUSTERS, list(clusters))
        if not dry_run and archive is not None:
            for row in deleted:
                archive.write(json.dumps(row, default=str) + "\n")
            archive.flush()
    except BaseException:
        await tx.rollback()
        raise
    if dry_run:
        await tx.rollback()
    else:
        await tx.commit()

    if deleted:
        stats.items_changed += 1
        stats.entities_deleted += len(deleted)
    stats.clusters_touched += len(clusters)


async def main(dry_run: bool, batch_size: int, topic_id: str | None, archive_path: str) -> None:
    dsn = os.environ.get("POSTGRES_URL")
    if not dsn:
        raise SystemExit("POSTGRES_URL env var required")
    pool = await create_db_pool(dsn, min_size=1, max_size=1)
    try:
        async with pool.acquire() as conn:
            with open(archive_path, "a", encoding="utf-8") as archive:
                await backfill(
                    conn,
                    dry_run=dry_run,
                    batch_size=batch_size,
                    archive=archive,
                    topic_id=topic_id,
                )
    finally:
        await pool.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Remove identifiers extracted from ad links")
    parser.add_argument("--dry-run", action="store_true", help="Count without writing")
    parser.add_argument(
        "--archive",
        required=True,
        help="JSONL file the deleted extracted_entities rows are appended to",
    )
    parser.add_argument("--topic-id", default=None, help="Limit the run to one topic")
    parser.add_argument("--batch-size", type=int, default=500)
    args = parser.parse_args()
    asyncio.run(main(args.dry_run, args.batch_size, args.topic_id, args.archive))
