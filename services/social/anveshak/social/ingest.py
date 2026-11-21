"""Content ingestion for social adapters.

All four adapters (Telegram, Reddit, Bluesky, X) call ingest_raw_item() to
insert a RawItem into content_items and enqueue the analyse_content ARQ job.
This is the same pipeline as the scraper — social content is not special.

Criteria 3.4: raw items from all adapters → same content_items table.
Criteria 1.5 / 3.4: ON CONFLICT(content_hash) DO NOTHING dedup.
Criteria 4.2: social adapters download media attachments (raw.media_urls).
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import asyncpg
import structlog
from anveshak.db import DBConnection
from anveshak.jobs import enqueue_analyse_content
from anveshak.media.downloader import download_media_asset
from anveshak.quality import ContentOrigin, classify
from anveshak.source_rubric import NEUTRAL_BASELINE, creation_score, load_rubric, rubric_changed_by
from arq import ArqRedis

from .adapters.base import RawItem
from .metrics import content_quality_verdicts_total, social_ingest_source_dropped_total
from .settings import settings

log = structlog.get_logger(__name__)

# ---------------------------------------------------------------------------
# SQL — module-level constants (patterns.md convention)
# ---------------------------------------------------------------------------

SQL_GET_SOURCE_BY_HANDLE = """
    SELECT id, name, credibility_score, labels
    FROM sources
    WHERE url_or_handle = $1 AND platform = $2 AND is_active = TRUE
    LIMIT 1
"""

# A source a search adapter discovered: the account a post came from (ADR 0014).
# The id is derived from platform and handle, so two workers that discover one
# account at once write one row. sources has no unique index on the handle,
# and this conflict target is the only race guard; no migration is needed.
SQL_INSERT_DISCOVERED_SOURCE = """
    INSERT INTO sources (
        id, name, url_or_handle, platform, credibility_score,
        auto_score_enabled, is_active, labels, org_id
    )
    VALUES ($1, $2, $3, $4, $5, TRUE, TRUE, $6, $7)
    ON CONFLICT (id) DO NOTHING
"""

# The lookup for a search adapter, which may create a row on a miss. Two
# kinds of row are usable for the topic's org ($3):
#   - one this org already sees through org_sources, which wins, so a source
#     the org's analysts registered by hand is used as it is;
#   - the discovered row, which every org shares.
# A row another org registered by hand is never used: linking it would show
# that org's private name and score to this one. The account is then served
# by the discovered row instead. Switched-off rows are returned too, so an
# account an analyst switched off is dropped rather than registered again.
SQL_GET_USABLE_SOURCE_BY_HANDLE = """
    SELECT s.id, s.name, s.credibility_score, s.labels, s.is_active
    FROM sources s
    WHERE s.url_or_handle = $1 AND s.platform = $2
      AND (
        EXISTS (SELECT 1 FROM org_sources os WHERE os.source_id = s.id AND os.org_id = $3)
        OR s.labels ? 'discovered_by'
      )
    ORDER BY EXISTS (
        SELECT 1 FROM org_sources os WHERE os.source_id = s.id AND os.org_id = $3
    ) DESC, s.created_at
    LIMIT 1
"""

# Re-read by id after the insert, which may have lost a race to another
# worker or met a row switched off since the lookup.
SQL_GET_SOURCE_BY_ID = """
    SELECT id, name, credibility_score, labels, is_active
    FROM sources
    WHERE id = $1
"""

# Follow an account's rename. Only a discovered row is renamed, and only while
# its name is still the one the worker last wrote (labels.discovered_name). A
# name an analyst gave it, on a row they registered or on a discovered row they
# renamed, is never overwritten by what the account calls itself.
SQL_REFRESH_DISCOVERED_SOURCE_NAME = """
    UPDATE sources
    SET name = $2,
        labels = labels || jsonb_build_object('discovered_name', $2::text),
        updated_at = now()
    WHERE id = $1 AND name <> $2
      AND labels ? 'discovered_by'
      AND name = labels->>'discovered_name'
"""

# Sources are global and org_sources decides who sees one. Run on every hit
# as well as on create, so a second org that meets the account sees it too.
SQL_LINK_ORG_SOURCE = """
    INSERT INTO org_sources (org_id, source_id)
    VALUES ($1, $2)
    ON CONFLICT (org_id, source_id) DO NOTHING
"""

# Same statement as the API's, for the creation baseline the rubric sets.
SQL_INSERT_CREDIBILITY_AUDIT = """
    INSERT INTO credibility_audit_log
        (id, source_id, old_score, new_score, reason, changed_by, created_at, labels, org_id)
    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
"""

_DISCOVERED_SOURCE_LABELS: dict[str, str] = {
    "classification": "OPEN",
    "domain": "social",
    "owner_org": "anveshak",
}

SQL_INSERT_CONTENT = """
    INSERT INTO content_items (
        id, topic_id, source_id, raw_text, clean_text, language,
        content_hash, url, captured_at, credibility_score_at_capture,
        created_at, updated_at, labels,
        forwarded_from_channel_id, forwarded_from_channel_name, org_id,
        published_at, content_quality, quality_gate, quality_ruleset
    )
    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17,
            $18, $19, $20)
    ON CONFLICT(content_hash) DO NOTHING
    RETURNING id
"""

SQL_INSERT_MEDIA_ASSET = """
    INSERT INTO media_assets (
        id, content_item_id, asset_type, storage_path, content_hash, labels
    )
    VALUES ($1, $2, $3, $4, $5,
            '{"classification":"OPEN","domain":"vision","owner_org":"anveshak"}'::jsonb)
    ON CONFLICT (content_hash) DO NOTHING
"""

SQL_GET_MEDIA_ASSET_BY_HASH = "SELECT id FROM media_assets WHERE content_hash = $1"

# Key under which the date signal name is written into the content labels.
# Deliberately identical to PUBLICATION_TIME_SIGNAL_LABEL in the scraper's
# publication_time module: an analyst reads one label across collected and
# imported content, and social cannot import the scraper package to say the
# same word. A unit test asserts the two stay equal.
PUBLICATION_TIME_SIGNAL_LABEL = "publication_time_signal"

# Labels an item never sets for itself. Classification in particular is the
# pipeline's to assert, and a source that could set it could declassify itself.
RESERVED_LABEL_KEYS = frozenset({"classification", "domain", "owner_org", "source_id"})


# ---------------------------------------------------------------------------
# Helpers — same logic as scraper/normalise.py (no shared dep to avoid coupling)
# ---------------------------------------------------------------------------


def _normalise(text: str) -> str:
    """Lowercase and collapse whitespace."""
    return re.sub(r"\s+", " ", text.lower()).strip()


def discovered_source_id(platform: str, url_or_handle: str) -> str:
    """Deterministic id for a discovered source, the same in every worker."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"anveshak:source:{platform}:{url_or_handle}"))


async def _resolve_source(
    conn: DBConnection,
    raw: RawItem,
    adapter_id: str,
    *,
    org_id: str | None,
    registers_sources: bool,
) -> asyncpg.Record | dict[str, Any] | None:
    """Return the source row an item belongs to, or None to drop the item.

    A row that already has the handle wins, so a source an analyst registered
    by hand is used as it is. Only a search adapter (registers_sources) may
    create a row, and only for a topic that belongs to an org, because
    sources.org_id is NOT NULL and org_sources decides who sees the row.
    """
    if not registers_sources:
        row = await conn.fetchrow(SQL_GET_SOURCE_BY_HANDLE, raw.source_handle, raw.platform)
        if row is None:
            _drop(raw, "unknown_source")
        return row

    # A search adapter's item is only usable with an org: the source is
    # registered under it, linked to it, and the item is written under it.
    if org_id is None:
        _drop(raw, "topic_has_no_org")
        return None

    # A search adapter sees switched-off rows too. Missing one here would
    # insert a second, active row for the account and undo the switch-off.
    row = await conn.fetchrow(
        SQL_GET_USABLE_SOURCE_BY_HANDLE, raw.source_handle, raw.platform, org_id
    )

    if row is None:
        row = await _register_source(conn, raw, adapter_id, org_id=org_id)
        if row is None:
            return None

    if not row["is_active"]:
        _drop(raw, "source_inactive", source_id=row["id"])
        return None

    await conn.execute(SQL_LINK_ORG_SOURCE, org_id, row["id"])

    labels = row["labels"] or {}
    # An item without author_handle carries only the fallback name the adapter
    # builds from the id. It never replaces a name the platform gave.
    if (
        raw.source_name
        and raw.author_handle
        and row["name"] != raw.source_name
        and "discovered_by" in labels
        and row["name"] == labels.get("discovered_name")
    ):
        await conn.execute(SQL_REFRESH_DISCOVERED_SOURCE_NAME, row["id"], raw.source_name)
        log.info(
            "social.ingest.source_renamed",
            source_id=row["id"],
            platform=raw.platform,
        )

    return row


# Log event for each reason an item is dropped for want of a source.
_DROP_EVENTS: dict[str, str] = {
    "unknown_source": "social.ingest.unknown_source",
    "source_inactive": "social.ingest.source_inactive",
    "topic_has_no_org": "social.ingest.source_not_registered",
    "source_vanished": "social.ingest.source_not_registered",
}


def _drop(raw: RawItem, reason: str, **extra: Any) -> None:
    """Count and log an item dropped because it has no usable source."""
    social_ingest_source_dropped_total.labels(platform=raw.platform, reason=reason).inc()
    log.warning(
        _DROP_EVENTS[reason],
        handle=raw.source_handle,
        platform=raw.platform,
        reason=reason,
        **extra,
    )


async def _register_source(
    conn: DBConnection,
    raw: RawItem,
    adapter_id: str,
    *,
    org_id: str,
) -> asyncpg.Record | dict[str, Any] | None:
    """Insert the source a search adapter discovered, and return its row.

    Runs inside the caller's transaction, with the content insert.
    """
    source_id = discovered_source_id(raw.platform, raw.source_handle)
    name = raw.source_name or raw.source_handle
    # The one resolution point for a Source's starting score (ADR 0004):
    # the rubric's baseline for an assessed account, neutral otherwise.
    rubric = load_rubric()
    score, basis, declaration = creation_score(raw.source_handle)
    status = await conn.execute(
        SQL_INSERT_DISCOVERED_SOURCE,
        source_id,
        name,
        raw.source_handle,
        raw.platform,
        score,
        _DISCOVERED_SOURCE_LABELS | {"discovered_by": adapter_id, "discovered_name": name},
        org_id,
    )
    inserted = status == "INSERT 0 1"
    if inserted and basis == "rubric" and declaration is not None:
        # Creation is not a change, so rule 8 does not require this row. It
        # is written anyway, as the API does: without it the only record of
        # why a source starts away from neutral is a log line.
        await conn.execute(
            SQL_INSERT_CREDIBILITY_AUDIT,
            str(uuid.uuid4()),
            source_id,
            NEUTRAL_BASELINE,
            score,
            rubric.reason_for(declaration),
            rubric_changed_by(rubric.version),
            datetime.now(UTC),
            _DISCOVERED_SOURCE_LABELS,
            org_id,
        )

    # Re-read by id: another worker may have written the row first, or an
    # analyst may have switched it off since. The caller checks is_active.
    row = await conn.fetchrow(SQL_GET_SOURCE_BY_ID, source_id)
    if row is None:
        # The insert neither wrote nor found a row, which only a concurrent
        # delete explains. Drop rather than guess.
        _drop(raw, "source_vanished", source_id=source_id)
        return None
    if inserted:
        log.info(
            "social.ingest.source_registered",
            source_id=source_id,
            handle=raw.source_handle,
            platform=raw.platform,
            adapter_id=adapter_id,
            credibility_score=score,
            credibility_basis=basis,
        )
    return row


# ---------------------------------------------------------------------------
# Core function
# ---------------------------------------------------------------------------


async def ingest_raw_item(
    raw: RawItem,
    topic_id: str,
    pool: asyncpg.Pool,
    arq_pool: ArqRedis,
    adapter_id: str,
    *,
    org_id: str | None = None,
    registers_sources: bool = False,
    contacted_sources: set[str] | None = None,
) -> bool:
    """Normalise a RawItem, insert into content_items, enqueue analyse_content.

    Args:
        raw:        RawItem yielded by an adapter.
        topic_id:   The topic being monitored.
        pool:       asyncpg connection pool.
        arq_pool:   ARQ Redis pool for enqueuing the NLP job.
        adapter_id: Adapter identifier (e.g. "reddit-v1") — recorded in labels.
        org_id:     The topic's org, written on the item and on any source
                    registered for it.
        registers_sources: The adapter's SourceAdapterBase.registers_sources.
                    When True an unknown handle is registered as a source
                    rather than dropped (ADR 0014).
        contacted_sources: When given, the id of the source the item came
                    from is added to it, dedup hit or not. The caller
                    records health once per source it reached.

    Returns:
        True  — new row inserted.
        False - dropped (no text, unknown or inactive source) or a dedup hit.
    """
    clean_text = _normalise(raw.raw_text)
    if not clean_text:
        log.warning("social.ingest.empty_text", url=raw.url, platform=raw.platform)
        return False

    # RawItem owns the dedup key so a platform with a durable ID (YouTube video
    # or comment) can opt out of text hashing via stable_id. Everything else
    # falls through to the normalised-text hash RawItem computes by default.
    content_hash = raw.content_hash()

    # A post that carries an image or video has its substance there, not in
    # the caption, so it is exempt rather than judged on a short caption. The
    # writer knows this before the media is downloaded (ADR 0011).
    origin = ContentOrigin.MEDIA if raw.media_urls else ContentOrigin.SOCIAL_POST
    verdict = classify(raw.raw_text, clean_text, origin=origin)

    # Resolve the source, then insert the item, in one transaction: a failed
    # insert leaves no source registered for an item that never landed.
    async with pool.acquire() as conn, conn.transaction():
        source_row = await _resolve_source(
            conn,
            raw,
            adapter_id,
            org_id=org_id,
            registers_sources=registers_sources,
        )
        if source_row is None:
            return False

        source_id: str = source_row["id"]
        credibility_score: float = source_row["credibility_score"]
        if contacted_sources is not None:
            contacted_sources.add(source_id)

        now = datetime.now(UTC)
        content_item_id = str(uuid.uuid4())

        # Build labels dict — engagement, author, reply metadata stored in JSONB
        labels_dict: dict[str, Any] = {
            "classification": "OPEN",
            "domain": "social",
            "owner_org": "anveshak",
            "source_id": adapter_id,
        }
        if raw.engagement:
            labels_dict["engagement"] = raw.engagement
        if raw.author_id:
            labels_dict["author_id"] = raw.author_id
        if raw.author_handle:
            labels_dict["author_handle"] = raw.author_handle
        if raw.reply_to_id:
            labels_dict["reply_to_id"] = raw.reply_to_id
        if raw.published_at_signal:
            labels_dict[PUBLICATION_TIME_SIGNAL_LABEL] = raw.published_at_signal
        if raw.extra_labels:
            labels_dict.update(
                {k: v for k, v in raw.extra_labels.items() if k not in RESERVED_LABEL_KEYS}
            )
        result = await conn.fetchrow(
            SQL_INSERT_CONTENT,
            content_item_id,
            topic_id,
            source_id,
            raw.raw_text,  # raw_text — untouched
            clean_text,  # clean_text — normalised
            raw.language or "en",  # language — adapter may pre-detect or leave for NLP
            content_hash,
            raw.url,
            raw.captured_at,
            credibility_score,  # snapshot at ingest time (not FK — criteria 1.6)
            now,
            now,
            labels_dict,  # jsonb object; the pool codec serialises it (ADR 0012)
            raw.forwarded_from_channel_id,  # Telegram Level 2 discovery
            raw.forwarded_from_channel_name,  # Telegram Level 2 discovery
            org_id,  # $16 — org_id for multi-tenancy
            # $17 — publication time as the platform stated it. NULL when the
            # platform gave none, never the collection time.
            raw.published_at,
            verdict.quality,  # $18-$20, decided before insert (ADR 0011)
            verdict.gate,
            verdict.ruleset,
        )

    if result is None:
        # ON CONFLICT(content_hash) DO NOTHING — duplicate, no row returned
        log.debug(
            "social.ingest.dedup",
            content_hash=content_hash,
            platform=raw.platform,
        )
        return False

    content_item_id = result["id"]
    content_quality_verdicts_total.labels(origin=origin, gate=verdict.gate).inc()

    # New row — enqueue NLP analysis job
    await enqueue_analyse_content(arq_pool, content_item_id)
    log.info(
        "social.ingest.inserted",
        content_item_id=content_item_id,
        platform=raw.platform,
        content_hash=content_hash,
    )

    # Phase 4: download media attachments (criteria 4.2)
    if raw.media_urls:
        await _download_media_attachments(
            media_urls=raw.media_urls,
            topic_id=topic_id,
            content_item_id=content_item_id,
            pool=pool,
            arq_pool=arq_pool,
        )

    return True


async def _download_media_attachments(
    media_urls: list[str],
    topic_id: str,
    content_item_id: str,
    pool: asyncpg.Pool,
    arq_pool: ArqRedis,
) -> None:
    """Download media attachments from a social post, create media_assets rows.

    Criteria 4.2: social adapters download media → same storage path pattern.
    Criteria 4.3–4.4: media_assets rows with content_hash of raw bytes.
    Never crashes ingest — all errors caught and logged.
    """
    for media_url in media_urls:
        try:
            dl = await download_media_asset(
                url=media_url,
                topic_id=topic_id,
                storage_root=Path(settings.media_storage_root),
                max_size_mb=settings.media_max_size_mb,
                timeout_s=30,
            )
            if dl is None:
                continue

            async with pool.acquire() as conn:
                await conn.execute(
                    SQL_INSERT_MEDIA_ASSET,
                    str(uuid.uuid4()),
                    content_item_id,
                    dl.asset_type,
                    dl.storage_path,
                    dl.content_hash,
                )
                row = await conn.fetchrow(SQL_GET_MEDIA_ASSET_BY_HASH, dl.content_hash)

            if row:
                await arq_pool.enqueue_job(
                    "run_vision_analysis", row["id"], _queue_name="arq:vision"
                )
                log.debug(
                    "social.ingest.vision_dispatched",
                    media_asset_id=row["id"],
                    asset_type=dl.asset_type,
                )

        except Exception as exc:
            log.debug(
                "social.ingest.media_download_failed",
                url=media_url,
                error=str(exc),
            )
