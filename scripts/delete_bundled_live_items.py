"""Delete content items that bundle a whole live-blog page into one row.

Before the scraper split live pages into posts (services/scraper/anveshak/
scraper/liveblog.py), a live page was stored as one item holding every post,
and each poll stored a fresh copy. Such an item mixes unrelated stories, so its
entities, its cluster and its signals are wrong, and it cannot be repaired by
re-analysis: the fix is a row per post, which the scraper now writes.

A bundle is an RSS item whose URL path has a segment named live and whose
URL has no fragment. Split BBC posts carry a #post-asset fragment. A post from
another outlet may be stored under its own path rather than a fragment, so
read the listing before confirming: the confirmation is only a count.

Run this only after the live-blog split is deployed, or the next poll stores
the bundle again.

Dry run by default: it lists each row with its length and capture time, the
rows that depend on it, and every report that names it. A report keeps its
text and its source_snapshot (rule 4), so the listing is the record of which
reports lose a live link.

    uv run python scripts/delete_bundled_live_items.py
    uv run python scripts/delete_bundled_live_items.py --execute

--execute asks for the number of rows to be typed back before it deletes. It
first writes every row to be deleted, with its entities, to a JSONL archive
(--archive-dir, default the current directory), then deletes in one
transaction, children first, and recounts each cluster a deleted row belonged
to, the same recount apply_verdict runs.

POSTGRES_URL is required.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from anveshak.db import DBConnection, create_db_pool
from anveshak.quality_db import SQL_RECOUNT_CLUSTER

# The host, then any path segments, then a segment named live.
SQL_SELECT_BUNDLES = r"""
    SELECT ci.id, ci.url, length(ci.clean_text) AS chars, ci.created_at,
           ci.narrative_cluster_id
    FROM content_items ci
    JOIN sources s ON s.id = ci.source_id
    WHERE s.platform = 'rss'
      AND ci.url ~ '^https?://[^/?#]+/([^?#]*/)?live(/|$|\?)'
      AND strpos(ci.url, '#') = 0
    ORDER BY ci.created_at
"""

# What is archived per row before it is deleted: the row and its entities.
SQL_ARCHIVE_ROWS = """
    SELECT to_jsonb(ci) - 'embedding' AS item,
           COALESCE(
               (SELECT jsonb_agg(to_jsonb(ee)) FROM extracted_entities ee
                WHERE ee.content_item_id = ci.id),
               '[]'::jsonb
           ) AS entities
    FROM content_items ci
    WHERE ci.id = ANY($1::text[])
"""

# Every table that references content_items, children of children first. All
# of these cascade, but deleting them explicitly lets the dry run count each
# one and keeps the order right if a cascade is ever removed.
DEPENDENT_DELETES: tuple[tuple[str, str], ...] = (
    (
        "vision_results",
        "DELETE FROM vision_results WHERE media_asset_id IN "
        "(SELECT id FROM media_assets WHERE content_item_id = ANY($1::text[]))",
    ),
    ("media_assets", "DELETE FROM media_assets WHERE content_item_id = ANY($1::text[])"),
    (
        "extracted_entities",
        "DELETE FROM extracted_entities WHERE content_item_id = ANY($1::text[])",
    ),
    (
        "near_duplicates",
        "DELETE FROM near_duplicates WHERE content_item_a_id = ANY($1::text[]) "
        "OR content_item_b_id = ANY($1::text[])",
    ),
    (
        "identifier_cluster_items",
        "DELETE FROM identifier_cluster_items WHERE content_item_id = ANY($1::text[])",
    ),
    (
        "keyword_alert_triggers",
        "DELETE FROM keyword_alert_triggers WHERE content_item_id = ANY($1::text[])",
    ),
    (
        "topic_content_items",
        "DELETE FROM topic_content_items WHERE content_item_id = ANY($1::text[])",
    ),
    (
        "tracker_content_items",
        "DELETE FROM tracker_content_items WHERE content_item_id = ANY($1::text[])",
    ),
    (
        "tracker_content_exclusions",
        "DELETE FROM tracker_content_exclusions WHERE content_item_id = ANY($1::text[])",
    ),
)

SQL_DELETE_ITEMS = "DELETE FROM content_items WHERE id = ANY($1::text[])"

# A report names an item by its id or its URL in the rendered text.
SQL_REPORTS_CITING = """
    SELECT DISTINCT r.id, r.topic_id, r.report_type, r.generated_at
    FROM reports r
    JOIN content_items ci ON ci.id = ANY($1::text[])
    WHERE strpos(coalesce(r.content_md, ''), ci.id) > 0
       OR strpos(coalesce(r.content_md, ''), ci.url) > 0
    ORDER BY r.generated_at
"""


def _count_sql(delete_sql: str) -> str:
    """The SELECT count(*) matching a DELETE in DEPENDENT_DELETES."""
    return delete_sql.replace("DELETE FROM", "SELECT count(*) FROM", 1)


@dataclass(frozen=True)
class Bundle:
    id: str
    url: str
    chars: int
    created_at: object
    cluster_id: str | None


@dataclass(frozen=True)
class Plan:
    bundles: tuple[Bundle, ...]
    dependents: dict[str, int]
    reports: tuple[tuple[str, str, str, object], ...]

    @property
    def ids(self) -> list[str]:
        return [b.id for b in self.bundles]


async def plan_deletion(conn: DBConnection) -> Plan:
    """Find the bundles and everything deleting them touches. Writes nothing."""
    rows = await conn.fetch(SQL_SELECT_BUNDLES)
    bundles = tuple(
        Bundle(r["id"], r["url"], r["chars"], r["created_at"], r["narrative_cluster_id"])
        for r in rows
    )
    ids = [b.id for b in bundles]
    dependents = {
        table: int(await conn.fetchval(_count_sql(sql), ids) or 0)
        for table, sql in DEPENDENT_DELETES
    }
    reports = tuple(
        (r["id"], r["topic_id"], r["report_type"], r["generated_at"])
        for r in await conn.fetch(SQL_REPORTS_CITING, ids)
    )
    return Plan(bundles=bundles, dependents=dependents, reports=reports)


async def archive_bundles(conn: DBConnection, plan: Plan, archive_dir: Path) -> Path:
    """Write every planned row, with its entities, to a JSONL file. Returns its path."""
    archive_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = archive_dir / f"bundled_live_items-{stamp}.jsonl"
    rows = await conn.fetch(SQL_ARCHIVE_ROWS, plan.ids)
    with path.open("w", encoding="utf-8") as out:
        for row in rows:
            out.write(json.dumps({"item": row["item"], "entities": row["entities"]}, default=str))
            out.write("\n")
    return path


async def delete_bundles(conn: DBConnection, plan: Plan) -> int:
    """Delete the planned rows in one transaction and recount their clusters.

    Returns the number of content_items deleted.
    """
    ids = plan.ids
    clusters = sorted({b.cluster_id for b in plan.bundles if b.cluster_id})
    async with conn.transaction():
        for _, sql in DEPENDENT_DELETES:
            await conn.execute(sql, ids)
        status = await conn.execute(SQL_DELETE_ITEMS, ids)
        for cluster_id in clusters:
            await conn.execute(SQL_RECOUNT_CLUSTER, cluster_id)
    return int(status.split()[-1])


def render(plan: Plan) -> str:
    lines = [f"{len(plan.bundles)} bundled live-page item(s):"]
    lines.extend(f"  {b.id}  {b.chars:>7} chars  {b.created_at}  {b.url}" for b in plan.bundles)
    lines.append("dependent rows:")
    lines.extend(f"  {table:<28} {n}" for table, n in plan.dependents.items())
    lines.append(f"reports naming a bundle: {len(plan.reports)}")
    lines.extend(
        f"  {rid}  topic={topic}  {kind}  generated_at={at}"
        for rid, topic, kind, at in plan.reports
    )
    return "\n".join(lines)


async def _main(execute: bool, archive_dir: Path) -> int:
    postgres_url = os.environ.get("POSTGRES_URL")
    if not postgres_url:
        print("POSTGRES_URL is not set; refusing to guess a database.", file=sys.stderr)
        return 2
    pool = await create_db_pool(postgres_url)
    try:
        async with pool.acquire() as conn:
            plan = await plan_deletion(conn)
            print(render(plan))
            if not plan.bundles:
                return 0
            if not execute:
                print("dry run: nothing deleted. Re-run with --execute to delete.")
                return 0
            typed = input(f"Type {len(plan.bundles)} to delete these rows: ").strip()
            if typed != str(len(plan.bundles)):
                print("confirmation did not match; nothing deleted.")
                return 1
            archive = await archive_bundles(conn, plan, archive_dir)
            print(f"archived {len(plan.bundles)} row(s) to {archive}")
            deleted = await delete_bundles(conn, plan)
            print(f"deleted {deleted} content item(s).")
    finally:
        await pool.close()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--execute", action="store_true", help="delete after confirmation")
    parser.add_argument(
        "--archive-dir", type=Path, default=Path("."), help="where the JSONL archive is written"
    )
    args = parser.parse_args()
    return asyncio.run(_main(args.execute, args.archive_dir))


if __name__ == "__main__":
    sys.exit(main())
