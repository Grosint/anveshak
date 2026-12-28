"""Re-extract stored web and RSS articles with the current extractor, in place.

Items stored before the extractor change hold Crawl4AI raw_markdown, the whole
page as text, or for The Hindu only the RSS summary, because the account menu
in that markdown read as a paywall. Their embeddings encode site layout, and
clusters formed per outlet. This script replaces that text and sends each item
back through analysis.

It runs inside the scraper container, which has the browser the fetch needs:

    docker cp scripts/reextract_content.py anveshak-scrape-web-worker-1:/tmp/
    docker exec anveshak-scrape-web-worker-1 python /tmp/reextract_content.py --dry-run
    docker exec anveshak-scrape-web-worker-1 python /tmp/reextract_content.py

What one item gets:

- Text, title, hashes, quality and language are recomputed, in place. In place
  rather than as a new row, so the next poll, which computes the same hash from
  the same page, deduplicates against this row instead of inserting it again.
- An RSS item still in its feed takes exactly what the poll would compute,
  feed body included, read through fetch_rss_items. Anything else is fetched
  from its URL.
- Everything derived from the old text is cleared so analysis derives it again:
  embedding, translation, relevance, entity MinHash, stance, hostility, its
  extracted entities and its near-duplicate pairs. apply_verdict enqueues
  analyse_content for a good item, because the orphan sweep only looks at
  items created in the last hour.
- The new verdict is stored through anveshak.quality_db.apply_verdict, the one
  way a stored verdict changes (ADR 0011), after the text is committed.
- An item whose new text matches another row's is that row's duplicate. It is
  marked low_quality with gate duplicate rather than deleted, since trackers
  and alerts may cite it.
- An item whose page is refused as a body is left as it is: not rewritten,
  not deleted, not re-verdicted. Refused means the page fails the gate its
  writer applies before storing: judge_fetched_body for an RSS item,
  judge_page_body with scraper_page_body_min_chars for a web page. A fetch
  that failed, a page with no text, and a URL robots.txt now disallows are
  refused too: a page that did not load today says nothing about the body
  stored before. So is an RSS item still in its feed whose page the poll
  refused for any reason but a paywall.
- A summary the poll kept for a paywall replaces the stored body only when
  that body is the teaser the poll once stored as the article, and the page is
  walled today too; one stored whole while the article was still free is kept.
- An item whose page is walled and whose stored body is that page's teaser,
  with no feed summary to replace it, is marked low_quality with gate paywall.
  The teaser reads as a short article, so the rules alone would keep it good.
- Duplicate and paywall are override verdicts, which
  scripts/reclassify_quality.py leaves alone.
- Each fetched item gets a browser of its own, as the poll's fetches do. One
  browser shared across the run carried The Hindu's per-session meter from one
  page to the next, and walled every article after the second.
- An item that fails for any other reason is counted as an error and left as
  it is, and the run goes on.
- credibility_score is not touched, so no credibility_audit_log rows are due.

After the items, even when the run stops part-way, each affected topic's active clusters are archived and their
members unlinked, because their centroids encode the old text. The analyst's
cluster loop then clusters the re-embedded items from scratch.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any, Final, Literal

import asyncpg
from anveshak.db import create_db_pool
from anveshak.quality import override_verdict
from anveshak.quality_db import apply_verdict
from anveshak.scraper.body_gate import REFUSED_FETCH_FAILED, REFUSED_PAYWALL, judge_page_body
from anveshak.scraper.derive import DerivedContent, derive_content
from anveshak.scraper.fetch import (
    BODY_LABEL_KEYS,
    BodyExtension,
    BodyFormat,
    FetchedArticle,
    body_labels,
)
from anveshak.scraper.rss import (
    BODY_SOURCE_LABEL,
    BODY_SOURCE_PAGE,
    BodySource,
    FallbackReason,
)

PLATFORMS = ("web", "rss")
SUMMARY_MARKER = "=== reextract summary ==="
# Rewritten items shown in the summary, so a run can be eyeballed.
SUMMARY_SAMPLE_SIZE = 12
# Progress is printed every this many items.
PROGRESS_EVERY = 25
# A stored body at most this much longer than the teaser a walled page shows
# today is that teaser, stored before the wall was recognised. Room for an ad
# caption or a byline the extraction kept one day and dropped the next.
TEASER_SLACK_CHARS = 200
# Why a paywall summary was refused for a row.
RowRefusal = Literal[
    "stored_body_longer_than_teaser",
    "teaser_unreadable",
    "page_not_walled_now",
    "live_post_gone",
]
NOT_THE_TEASER: Final[RowRefusal] = "stored_body_longer_than_teaser"
TEASER_UNREADABLE: Final[RowRefusal] = "teaser_unreadable"
NOT_WALLED_NOW: Final[RowRefusal] = "page_not_walled_now"
# A live blog post whose page no longer holds it.
LIVE_POST_GONE: Final[RowRefusal] = "live_post_gone"

# Outcomes for one item.
REPLACED = "replaced"
UNCHANGED = "unchanged"
WALLED = "walled"
DUPLICATE = "duplicate"
REFUSED = "refused"
ERROR = "error"

SQL_SELECT_ITEMS = """
    SELECT ci.id, ci.topic_id, ci.source_id, ci.url, ci.content_hash, ci.title,
           LENGTH(ci.raw_text) AS raw_chars,
           s.platform, s.name AS source_name, s.url_or_handle
    FROM content_items ci
    JOIN sources s ON s.id = ci.source_id
    WHERE s.platform = ANY($1::text[])
      AND ci.url IS NOT NULL
      AND ($2::text IS NULL OR s.name ILIKE '%' || $2 || '%' ESCAPE '\')
    ORDER BY ci.created_at ASC
    LIMIT $3
"""

SQL_DELETE_ENTITIES = "DELETE FROM extracted_entities WHERE content_item_id = $1"

SQL_DELETE_NEAR_DUPLICATES = """
    DELETE FROM near_duplicates WHERE content_item_a_id = $1 OR content_item_b_id = $1
"""

SQL_HASH_TAKEN = "SELECT id FROM content_items WHERE content_hash = $1 AND id <> $2"

SQL_UPDATE_TEXT = """
    UPDATE content_items
    SET raw_text = $2,
        clean_text = $3,
        content_hash = $4,
        clean_hash = $5,
        title = $6,
        language = $7,
        embedding = NULL,
        narrative_cluster_id = NULL,
        translated_text = NULL,
        translation_model = NULL,
        -- The pending offset points into the old text, and a queued
        -- translate_chunk would otherwise translate the new text from it.
        translation_pending_from = NULL,
        translation_pending_since = NULL,
        topic_relevance_score = NULL,
        entity_minhash = NULL,
        stance = NULL,
        hostility = NULL,
        -- The new body is the fetched page, which the RSS skip reads from the
        -- labels (ADR 0013). Merged, so every other label is kept, except
        -- the keys in $9, BODY_LABEL_KEYS, which describe the old body and
        -- are set again only when the new body has them.
        labels = (labels - $9::text[]) || $8,
        updated_at = NOW()
    WHERE id = $1
"""

SQL_ARCHIVE_TOPIC_CLUSTERS = """
    UPDATE narrative_clusters
    SET archived_at = NOW()
    WHERE topic_id = ANY($1::text[]) AND archived_at IS NULL
    RETURNING id
"""

SQL_UNLINK_ARCHIVED_MEMBERS = """
    UPDATE content_items
    SET narrative_cluster_id = NULL, updated_at = NOW()
    WHERE narrative_cluster_id = ANY($1::text[])
"""


def escape_like(value: str) -> str:
    """Escape LIKE wildcards, so --source matches the text typed and no more."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def plan_item(
    *,
    stored_hash: str,
    body: str,
    declared_title: str | None,
) -> tuple[str, DerivedContent | None]:
    """Decide what one item becomes. Returns the outcome and, to replace, the new fields."""
    derived = derive_content(body, declared_title)
    if derived.content_hash == stored_hash:
        return UNCHANGED, None
    return REPLACED, derived


async def _feed_items(feed_url: str, limiter: Any) -> dict[str, Any]:
    """Return the feed's current items by URL, as the next poll would see them."""
    from anveshak.scraper.rss import fetch_rss_items

    return {item.url: item for item in await fetch_rss_items(feed_url, limiter=limiter)}


@dataclass(frozen=True)
class _Body:
    """What one item's URL yields today, and where the body came from.

    text is None when nothing was fetched. refused is the reason the body was
    refused, in which case the stored row is left as it is.
    """

    text: str | None
    title: str | None
    body_source: BodySource = BODY_SOURCE_PAGE
    body_extension: BodyExtension | None = None
    body_format: BodyFormat | None = None
    refused: FallbackReason | RowRefusal | None = None
    # Set with refused paywall when the stored body is the teaser the walled
    # page shows, so the row is marked low_quality rather than left as it is.
    walled_teaser: bool = False

    def labels(self) -> dict[str, str]:
        """The labels a rewritten row takes from this body, merged into its own."""
        return {
            BODY_SOURCE_LABEL: self.body_source,
            **body_labels(self.body_extension, self.body_format),
        }


def _is_teaser(row: asyncpg.Record, teaser: str) -> bool:
    """True when the stored body is no longer than the teaser a walled page shows."""
    return int(row["raw_chars"] or 0) <= len(teaser) + TEASER_SLACK_CHARS


async def _fetch_page(url: str, limiter: Any) -> FetchedArticle | None:
    """Fetch url as the jobs do: the per-domain gap, robots.txt, a browser of its own.

    None when robots.txt disallows it.
    """
    from anveshak.scraper.fetch import check_robots_allowed, fetch_article

    await limiter.wait(url)
    if not await check_robots_allowed(url):
        return None
    return await fetch_article(url)


async def _feed_body(item: Any, row: asyncpg.Record, limiter: Any) -> _Body:
    """The body the poll computed for an item still in its feed.

    A feed summary the poll fell back to for any reason but a paywall is
    refused: the page did not load this time, which says nothing about the
    body stored before.

    A summary kept for a paywall replaces only a stored teaser, never a body
    stored whole while the article was free: The Hindu walls some articles
    after publication. The stored body is the teaser when it is no longer than
    the teaser the page shows today, read in a browser of its own. That page
    has to be walled today too: a wall the poll met may have been a meter, and
    a free page today says nothing about which body is stored.
    """
    if item.body_is_feed_fallback and item.fallback_reason != REFUSED_PAYWALL:
        return _Body(text=None, title=item.title, refused=item.fallback_reason)
    if item.body_is_feed_fallback:
        from anveshak.scraper.settings import settings

        url = row["url"]
        page = await _fetch_page(url, limiter)
        if page is None:
            return _Body(text=None, title=item.title, refused=REFUSED_FETCH_FAILED)
        teaser = (page.text or "").strip()
        if not teaser:
            return _Body(text=None, title=item.title, refused=TEASER_UNREADABLE)
        _, reason = judge_page_body(page, url, min_chars=settings.rss_full_text_min_chars)
        if reason != REFUSED_PAYWALL:
            return _Body(text=None, title=item.title, refused=NOT_WALLED_NOW)
        if not _is_teaser(row, teaser):
            return _Body(text=None, title=item.title, refused=NOT_THE_TEASER)
    return _Body(
        text=item.raw_text,
        title=item.title,
        body_source=item.body_source,
        body_extension=item.body_extension,
        body_format=item.body_format,
    )


async def _fetch_body(row: asyncpg.Record, limiter: Any) -> _Body:
    """Fetch one item's URL, in a browser of its own, and judge the body.

    The same gates the jobs apply: robots.txt, the per-domain gap, and the gate
    a writer applies before storing a page, with the bar of the writer that
    stored the row: judge_fetched_body for an RSS item, judge_page_body with
    scraper_page_body_min_chars for a web page.

    A live blog post's row is read from its own post on the live page, as the
    poll split it, never as the whole page.

    Every refusal leaves the row as it is, a fetch that failed included: a page
    that did not load today says nothing about the body stored before. The one
    exception is a walled page whose teaser is what the row holds, which is
    marked for _process_row to mark low_quality.
    """
    from urllib.parse import urldefrag

    from anveshak.scraper.rss import judge_fetched_body, live_blog_items
    from anveshak.scraper.settings import settings

    url = row["url"]
    page_url = urldefrag(url).url
    article = await _fetch_page(page_url, limiter)
    if article is None:
        return _Body(text=None, title=None, refused=REFUSED_FETCH_FAILED)
    if row["platform"] == "rss":
        # The poll stores a live blog as one item per post, under the post's
        # URL. The page holds every post, so the row takes its own post alone.
        posts = await live_blog_items(article, page_url)
        if posts is not None:
            post = next((p for p in posts if p.url == url), None)
            if post is None:
                return _Body(text=None, title=None, refused=LIVE_POST_GONE)
            return _Body(text=post.raw_text, title=post.title)
        body, reason = judge_fetched_body(article, url, 0)
    else:
        body, reason = judge_page_body(article, url, min_chars=settings.scraper_page_body_min_chars)
    if body is None:
        teaser = (article.text or "").strip()
        return _Body(
            text=None,
            title=article.title,
            refused=reason or REFUSED_FETCH_FAILED,
            walled_teaser=reason == REFUSED_PAYWALL and _is_teaser(row, teaser),
        )
    return _Body(
        text=body,
        title=article.title,
        body_extension=article.body_extension,
        body_format=article.body_format,
    )


async def _write_replacement(
    pool: asyncpg.Pool,
    item_id: str,
    derived: DerivedContent,
    redis: Any,
    *,
    labels: dict[str, str],
) -> str:
    """Rewrite one row, clear what was derived from its old text, store its verdict.

    The verdict goes through apply_verdict after the text commits, so an
    analysis it enqueues reads the new text. labels are merged into the row's
    own, after any body_extension or body_format it carried is dropped.
    """
    try:
        async with pool.acquire() as conn, conn.transaction():
            await conn.execute(SQL_DELETE_ENTITIES, item_id)
            await conn.execute(SQL_DELETE_NEAR_DUPLICATES, item_id)
            await conn.execute(
                SQL_UPDATE_TEXT,
                item_id,
                derived.raw_text,
                derived.clean_text,
                derived.content_hash,
                derived.clean_hash,
                derived.title,
                derived.language,
                labels,
                list(BODY_LABEL_KEYS),
            )
    except asyncpg.UniqueViolationError:
        async with pool.acquire() as conn:
            await apply_verdict(conn, item_id, override_verdict("duplicate"), arq_pool=redis)
        return DUPLICATE
    async with pool.acquire() as conn:
        await apply_verdict(conn, item_id, derived.verdict, arq_pool=redis)
    return REPLACED


async def _archive_clusters(pool: asyncpg.Pool, topic_ids: set[str]) -> int:
    """Archive the topics' active clusters and unlink their members."""
    if not topic_ids:
        return 0
    async with pool.acquire() as conn, conn.transaction():
        cluster_ids = [
            r["id"] for r in await conn.fetch(SQL_ARCHIVE_TOPIC_CLUSTERS, list(topic_ids))
        ]
        await conn.execute(SQL_UNLINK_ARCHIVED_MEMBERS, cluster_ids)
    return len(cluster_ids)


async def reextract(
    postgres_url: str,
    redis_url: str,
    *,
    source: str | None,
    limit: int,
    dry_run: bool,
) -> dict:
    from anveshak.scraper.rate_limiter import DomainRateLimiter
    from arq import create_pool
    from arq.connections import RedisSettings

    pool = await create_db_pool(postgres_url, min_size=1, max_size=4)
    redis = None if dry_run else await create_pool(RedisSettings.from_dsn(redis_url))
    outcomes: Counter[str] = Counter()
    per_source: dict[str, Counter[str]] = defaultdict(Counter)
    samples: list[dict] = []
    touched_topics: set[str] = set()
    archived = 0

    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                SQL_SELECT_ITEMS,
                list(PLATFORMS),
                escape_like(source) if source else None,
                limit,
            )
        _progress(f"{len(rows)} items selected")

        limiter = DomainRateLimiter()
        feeds: dict[str, dict[str, Any]] = {}
        for feed_url in {r["url_or_handle"] for r in rows if r["platform"] == "rss"}:
            _progress(f"reading feed {feed_url}")
            try:
                feeds[feed_url] = await _feed_items(feed_url, limiter)
            except Exception as exc:
                _progress(f"feed failed, its items will be fetched one by one: {exc}")
                feeds[feed_url] = {}

        run = _Run(
            pool=pool,
            redis=redis,
            limiter=limiter,
            feeds=feeds,
            dry_run=dry_run,
            samples=samples,
        )
        for index, row in enumerate(rows, start=1):
            try:
                outcome = await _process_row(row, run)
            except Exception as exc:
                _progress(f"error on {row['url']}: {exc}")
                outcome = ERROR
            if outcome not in (UNCHANGED, REFUSED, ERROR):
                touched_topics.add(row["topic_id"])
            outcomes[outcome] += 1
            per_source[row["source_name"]][outcome] += 1
            if index % PROGRESS_EVERY == 0:
                _progress(f"{index}/{len(rows)} {dict(outcomes)}")
    finally:
        # Even a run that stopped part-way has rewritten rows whose topics still
        # carry centroids computed from the old text.
        if not dry_run:
            archived = await _archive_clusters(pool, touched_topics)
        if redis is not None:
            await redis.aclose()
        await pool.close()

    return {
        "dry_run": dry_run,
        "selected": sum(outcomes.values()),
        "outcomes": dict(outcomes),
        "per_source": {name: dict(counts) for name, counts in per_source.items()},
        "topics_touched": len(touched_topics),
        "clusters_archived": archived,
        "samples": samples,
    }


@dataclass
class _Run:
    """What every item in one run shares."""

    pool: asyncpg.Pool
    redis: Any
    limiter: Any
    feeds: dict[str, dict[str, Any]]
    dry_run: bool
    samples: list[dict] = field(default_factory=list)


async def _process_row(row: asyncpg.Record, run: _Run) -> str:
    """Re-extract one item and write the outcome. Returns the outcome name."""
    item_id = row["id"]
    feed_item = run.feeds.get(row["url_or_handle"], {}).get(row["url"])
    if feed_item is not None:
        body = await _feed_body(feed_item, row, run.limiter)
    else:
        body = await _fetch_body(row, run.limiter)
    if body.walled_teaser:
        if not run.dry_run:
            async with run.pool.acquire() as conn:
                await apply_verdict(conn, item_id, override_verdict("paywall"), arq_pool=run.redis)
        return WALLED
    if body.refused is not None or body.text is None:
        return REFUSED

    outcome, derived = plan_item(
        stored_hash=row["content_hash"],
        body=body.text,
        declared_title=body.title,
    )
    if outcome != REPLACED or derived is None:
        return outcome

    if run.dry_run:
        async with run.pool.acquire() as conn:
            taken = await conn.fetchval(SQL_HASH_TAKEN, derived.content_hash, item_id)
        outcome = DUPLICATE if taken else REPLACED
    else:
        outcome = await _write_replacement(
            run.pool, item_id, derived, run.redis, labels=body.labels()
        )

    if outcome == REPLACED and len(run.samples) < SUMMARY_SAMPLE_SIZE:
        run.samples.append(
            {
                "source": row["source_name"],
                "old_title": row["title"],
                "new_title": derived.title,
                "head": derived.clean_text[:160],
                "chars": len(derived.clean_text),
            }
        )
    return outcome


def _progress(message: str) -> None:
    print(f"[reextract] {message}", file=sys.stderr, flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--dry-run", action="store_true", help="Fetch and report, write nothing")
    parser.add_argument("--source", default=None, help="Only sources whose name contains this")
    parser.add_argument("--limit", type=int, default=100_000, help="At most this many items")
    args = parser.parse_args()

    os.environ.setdefault("LOG_LEVEL", "WARNING")
    postgres_url = os.environ.get("POSTGRES_URL")
    redis_url = os.environ.get("REDIS_URL")
    if not postgres_url or (not redis_url and not args.dry_run):
        print("POSTGRES_URL and REDIS_URL must be set; run inside the scraper container")
        return 2

    summary = asyncio.run(
        reextract(
            postgres_url,
            redis_url or "",
            source=args.source,
            limit=args.limit,
            dry_run=args.dry_run,
        )
    )
    # Crawl4AI writes its progress to stdout too, so the summary follows a marker.
    print(SUMMARY_MARKER)
    print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
