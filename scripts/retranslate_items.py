"""Re-analyse every translated item, so its whole text is translated.

Items analysed before chunked translation have a translation of their first
1500 chars at most, and items analysed before commit fb3baa6 have one that
dropped and invented sentences. Their entities, clusters and identifiers are
derived from that translation. analyse_content never repeats an analysed
item, so they are never redone on their own.

For each good item with a translation, this clears everything derived from
its text through anveshak.quality_db.reset_derived (entities, near-duplicate
pairs, embedding, translation, MinHash, cluster link, and the recount of the
cluster it leaves), then enqueues analyse_content. The verdict is untouched
(rule 13). The corpus is small, so every translated item is redone rather
than a selection by translation length.

Dry run by default: it lists the items and writes nothing.

    uv run python scripts/retranslate_items.py
    uv run python scripts/retranslate_items.py --execute

--execute asks for the number of items to be typed back first. POSTGRES_URL
is required. REDIS_URL defaults to the dev stack's published port.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from typing import Any

from anveshak.db import DBConnection, create_db_pool
from anveshak.jobs import enqueue_analyse_content
from anveshak.quality_db import reset_derived

DEFAULT_REDIS_URL = "redis://localhost:6379"

SQL_SELECT_TRANSLATED = """
    SELECT id, language, length(clean_text) AS source_chars,
           length(translated_text) AS translated_chars
    FROM content_items
    WHERE translated_text IS NOT NULL
      AND content_quality = 'good'
    ORDER BY created_at
"""

# Locked so a verdict change or an analysis cannot interleave with the reset.
SQL_LOCK_FOR_RESET = """
    SELECT narrative_cluster_id FROM content_items
    WHERE id = $1 AND content_quality = 'good'
    FOR UPDATE
"""


async def reset_item(conn: DBConnection, item_id: str) -> bool:
    """Clear what was derived from one item's text. False if it is gone or not good."""
    async with conn.transaction():
        row = await conn.fetchrow(SQL_LOCK_FOR_RESET, item_id)
        if row is None:
            return False
        await reset_derived(conn, item_id, row["narrative_cluster_id"])
    return True


async def retranslate(pool: Any, arq_pool: Any, item_ids: list[str]) -> tuple[int, int]:
    """Reset and enqueue each item. Returns (reset, enqueued)."""
    reset = enqueued = 0
    for item_id in item_ids:
        async with pool.acquire() as conn:
            if not await reset_item(conn, item_id):
                continue
        reset += 1
        enqueued += int(await enqueue_analyse_content(arq_pool, item_id))
    return reset, enqueued


async def _main(execute: bool) -> int:
    from arq import create_pool
    from arq.connections import RedisSettings

    postgres_url = os.environ.get("POSTGRES_URL")
    if not postgres_url:
        print("POSTGRES_URL is not set; refusing to guess a database.", file=sys.stderr)
        return 2
    pool = await create_db_pool(postgres_url)
    arq_pool = None
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(SQL_SELECT_TRANSLATED)
        print(f"{len(rows)} translated item(s):")
        for r in rows:
            ratio = (r["translated_chars"] or 0) / max(r["source_chars"] or 1, 1)
            print(
                f"  {r['id']}  {r['language']:<5} source={r['source_chars']:>6}  "
                f"translated={r['translated_chars']:>6}  ratio={ratio:.2f}"
            )
        if not rows:
            return 0
        if not execute:
            print("dry run: nothing changed. Re-run with --execute to re-analyse them.")
            return 0
        typed = input(f"Type {len(rows)} to reset and re-analyse these items: ").strip()
        if typed != str(len(rows)):
            print("confirmation did not match; nothing changed.")
            return 1
        arq_pool = await create_pool(
            RedisSettings.from_dsn(os.environ.get("REDIS_URL", DEFAULT_REDIS_URL))
        )
        reset, enqueued = await retranslate(pool, arq_pool, [r["id"] for r in rows])
        print(f"reset {reset} item(s), enqueued {enqueued} for analysis.")
    finally:
        await pool.close()
        if arq_pool is not None:
            await arq_pool.aclose()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--execute", action="store_true", help="reset and enqueue")
    args = parser.parse_args()
    return asyncio.run(_main(args.execute))


if __name__ == "__main__":
    sys.exit(main())
