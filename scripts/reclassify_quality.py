"""Reclassify content items decided under an older quality ruleset (ADR 0011).

Every verdict records the ruleset it was decided under: the rule version and
a hash of the thresholds. After a rule or a threshold changes, this script
finds the rows decided under any other ruleset, classifies each with the
origin its writer would have used, and passes it through apply_verdict, so a
downgrade clears what was derived from the text and an upgrade, or a good row
that was never analysed, is enqueued for analysis.

Rows carrying the override ruleset are left alone. Their verdict was set by a
script that knew what the text cannot show, such as a duplicate of another
row, and running the rules again would resurface them.

The origin of a stored row is rebuilt from its source platform and whether a
media asset is attached. A social post whose media failed to download was
exempt at insert and is judged on its text here; that is the one case where
the two can disagree, and the summary counts by origin so it can be seen.

Run from the repository root with the dev stack up:

    uv run python scripts/reclassify_quality.py --dry-run
    uv run python scripts/reclassify_quality.py

POSTGRES_URL and REDIS_URL default to the dev stack's published ports.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

import asyncpg
from anveshak.db import create_db_pool
from anveshak.quality import OVERRIDE_RULESET, classify, current_ruleset, origin_for
from anveshak.quality_db import VerdictChange, apply_verdict

DEFAULT_POSTGRES_URL = "postgresql://anveshak:change-me-in-production@localhost:5433/anveshak"
DEFAULT_REDIS_URL = "redis://localhost:6379"
DEFAULT_BATCH_SIZE = 200

# Keyset pagination on id, so rows rewritten during the run are not skipped or
# revisited the way an OFFSET would.
SQL_SELECT_STALE = """
    SELECT ci.id, ci.raw_text, ci.clean_text, ci.content_quality, s.platform,
           EXISTS (
               SELECT 1 FROM media_assets ma WHERE ma.content_item_id = ci.id
           ) AS has_media
    FROM content_items ci
    LEFT JOIN sources s ON s.id = ci.source_id
    WHERE ci.quality_ruleset <> $1
      AND ci.quality_ruleset <> $2
      AND ci.id > $3
    ORDER BY ci.id
    LIMIT $4
"""


@dataclass
class Summary:
    """What a run did, or would do in a dry run."""

    scanned: int = 0
    changed: int = 0
    enqueued: int = 0
    by_change: Counter[str] = field(default_factory=Counter)
    by_gate: Counter[str] = field(default_factory=Counter)
    by_origin: Counter[str] = field(default_factory=Counter)

    def render(self, ruleset: str, dry_run: bool) -> str:
        lines = [
            f"=== reclassify summary ({'dry run' if dry_run else 'applied'}) ===",
            f"ruleset    {ruleset}",
            f"scanned    {self.scanned}",
            f"changed    {self.changed} (quality differs from the stored verdict)",
            f"enqueued   {self.enqueued}",
        ]
        for title, counts in (
            ("change", self.by_change),
            ("gate of changed rows", self.by_gate),
            ("origin", self.by_origin),
        ):
            lines.append(f"by {title}:")
            lines.extend(f"  {key:<20} {n}" for key, n in counts.most_common())
        return "\n".join(lines)


def _change(previous: str, quality: str) -> VerdictChange:
    if previous == quality:
        return VerdictChange.RESTAMPED
    return VerdictChange.DOWNGRADED if quality == "low_quality" else VerdictChange.UPGRADED


async def reclassify(
    pool: asyncpg.Pool,
    arq_pool: Any | None,
    *,
    dry_run: bool,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> Summary:
    """Bring every row not under an override to the current ruleset."""
    ruleset = current_ruleset()
    summary = Summary()
    after = ""
    while True:
        async with pool.acquire() as conn:
            rows = await conn.fetch(SQL_SELECT_STALE, ruleset, OVERRIDE_RULESET, after, batch_size)
        if not rows:
            return summary
        for row in rows:
            origin = origin_for(row["platform"], has_media=row["has_media"])
            verdict = classify(row["raw_text"], row["clean_text"], origin=origin)
            summary.scanned += 1
            summary.by_origin[origin] += 1
            if dry_run:
                change = _change(row["content_quality"], verdict.quality)
            else:
                async with pool.acquire() as conn:
                    applied = await apply_verdict(conn, row["id"], verdict, arq_pool=arq_pool)
                change = applied.change
                summary.enqueued += int(applied.enqueued)
            summary.by_change[change] += 1
            if change in (VerdictChange.DOWNGRADED, VerdictChange.UPGRADED):
                summary.changed += 1
                summary.by_gate[verdict.gate] += 1
        after = rows[-1]["id"]


async def _main(dry_run: bool, batch_size: int) -> int:
    from arq import create_pool
    from arq.connections import RedisSettings

    pool = await create_db_pool(os.environ.get("POSTGRES_URL", DEFAULT_POSTGRES_URL))
    arq_pool = None
    if not dry_run:
        redis_url = os.environ.get("REDIS_URL", DEFAULT_REDIS_URL)
        arq_pool = await create_pool(RedisSettings.from_dsn(redis_url))
    try:
        summary = await reclassify(pool, arq_pool, dry_run=dry_run, batch_size=batch_size)
    finally:
        await pool.close()
        if arq_pool is not None:
            await arq_pool.aclose()
    print(summary.render(current_ruleset(), dry_run))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--dry-run", action="store_true", help="report, write nothing")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
    args = parser.parse_args()
    return asyncio.run(_main(args.dry_run, args.batch_size))


if __name__ == "__main__":
    sys.exit(main())
