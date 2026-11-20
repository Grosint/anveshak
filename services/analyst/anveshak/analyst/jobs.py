"""ARQ job definitions — Analyst service (criteria 1.11–1.18, 2.1–2.8).

WorkerSettings is the entry point for `arq services.analyst.jobs.WorkerSettings`.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime

import arq
import asyncpg
import structlog
from anveshak.clock import (
    ClockSettings,
    live_detection_suspended,
    log_clock_startup,
    parse_reference_time,
)
from anveshak.jobs import ANALYST_CONTROL_QUEUE, ANALYST_QUEUE, enqueue_translate_chunk
from anveshak.jobs.observer import observe_arq_outcomes
from anveshak.llm import LLMProviderSettings, log_provider_startup, resolve_provider
from anveshak.logging import configure_logging
from anveshak.tracing import configure_tracing
from prometheus_client import start_http_server

configure_logging("analyst-worker")
configure_tracing("analyst-worker")
from arq.connections import RedisSettings

from .backfill import backfill_topic as _backfill_topic
from .clustering import run_clustering as _run_clustering
from .concern import score_against_taxonomy
from .credibility import (
    run_contradiction_update,
    run_credibility_update,
    run_cross_verification_update,
)
from .detection import detect_candidate_topics
from .embeddings import encode_text, load_encoder
from .entity_minhash import compute_entity_minhash
from .geocoding import geocode_and_store
from .geocoding_backfill import backfill_geocoding
from .identifiers import extract_identifiers_from
from .keyword_alerts import check_keyword_alerts
from .keywords import extract_keywords
from .labeller import generate_label_for_cluster
from .llm_discovery import suggest_source_types_job
from .metrics import REGISTRY as METRICS_REGISTRY
from .metrics import (
    analyst_clusters_created_total,
    analyst_content_skipped_quality_total,
    analyst_embedding_completed_total,
    analyst_identifiers_extracted_total,
    analyst_nlp_duration_seconds,
    analyst_nlp_jobs_total,
    analyst_relevance_score,
    analyst_template_matches_total,
    arq_jobs_expired_total,
    arq_jobs_failed_total,
)
from .mobilization_confirm import confirm_candidates, log_confirmation_startup
from .nlp import detect_language, is_model_loaded, load_models, parse_entities
from .relevance import build_topic_query_embedding, compute_topic_relevance
from .sentiment import analyse_sentiment
from .settings import settings
from .situation_naming import enqueue_due_namings, name_situation
from .situations import bind_situations
from .stance import score_cluster
from .templates import BUILTIN_TEMPLATES, ScamTemplate, match_templates
from .translation import needs_translation, translate_to_english
from .translation_progress import (
    chunk_budget,
    finish_translation,
    item_minhash,
    next_offset,
)

log = structlog.get_logger(__name__)

# ---------------------------------------------------------------------------
# SQL — module-level constants
# ---------------------------------------------------------------------------

SQL_GET_CONTENT = """
    SELECT ci.id, ci.clean_text, ci.topic_id,
           t.name AS topic_name, t.keywords AS topic_keywords,
           t.topic_relevance_threshold,
           s.platform,
           ci.content_quality, ci.quality_gate,
           ci.embedding IS NOT NULL AS already_analysed,
           ci.labels AS item_labels
    FROM content_items ci
    JOIN topics t ON ci.topic_id = t.id
    LEFT JOIN sources s ON ci.source_id = s.id
    WHERE ci.id = $1
"""

# Every labels key the analyst writes. The NLP update removes them all before
# merging, so a re-analysis that no longer finds a template match, a concern
# score or an identifier does not keep the earlier run's value. The
# mobilization confirmation is derived from the text, so it goes too. Keys the
# writer stored (classification, engagement, author) are never in this list.
ANALYST_LABEL_KEYS: tuple[str, ...] = (
    "sentiment",
    "keywords",
    "concern",
    "scam_template",
    "template_confidence",
    "matched_keywords",
    "extracted_identifiers",
    "mobilization_confirmation",
)
_ANALYST_LABEL_KEYS_SQL = "ARRAY[" + ", ".join(f"'{k}'" for k in ANALYST_LABEL_KEYS) + "]"

SQL_UPDATE_CONTENT_NLP = f"""
    UPDATE content_items
    SET embedding              = $1::vector,
        language               = $2,
        translated_text        = $3,
        translation_model      = $4,
        -- Merge: engagement, author and the classification the writer
        -- stored stay; the analyst's own keys are replaced wholesale.
        labels                 = (labels - {_ANALYST_LABEL_KEYS_SQL}::text[]) || $5::jsonb,
        updated_at             = $6,
        topic_relevance_score  = $7,
        entity_minhash         = $9,
        -- Set when text is left to translate. The item is held out of
        -- clustering, signals and RAG until translate_chunk clears it.
        translation_pending_from  = $10::integer,
        translation_pending_since = CASE WHEN $10::integer IS NULL THEN NULL ELSE $6::timestamptz END
    WHERE id = $8
      AND embedding IS NULL
      -- A verdict downgraded by apply_verdict while this job ran wins: the
      -- write is refused and the entities are not inserted (ADR 0011).
      AND content_quality = 'good'
"""  # nosec B608 - interpolates module constants only, never input

SQL_INSERT_ENTITY = """
    INSERT INTO extracted_entities (
        id, content_item_id, entity_type, entity_text, confidence,
        language, created_at, labels
    )
    VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
"""

SQL_GET_TEMPLATES_FOR_TOPIC = """
    SELECT st.name, st.display, st.category,
           st.keywords, st.min_keyword_hits,
           st.expected_identifiers, st.severity,
           st.reference_embedding, st.legal_sections,
           CASE WHEN tt.topic_id IS NOT NULL THEN true ELSE false END AS is_linked
    FROM scam_templates st
    LEFT JOIN topic_templates tt
        ON tt.template_id = st.id AND tt.topic_id = $1
    WHERE st.org_id IS NULL
       OR st.org_id = (SELECT org_id FROM topics WHERE id = $1)
    ORDER BY st.severity DESC, st.name ASC
"""

SQL_GET_CHUNK_STATE = """
    SELECT clean_text, language, content_quality, translation_pending_from,
           labels AS item_labels
    FROM content_items
    WHERE id = $1
"""

# Compare-and-set on the offset this chunk was enqueued for. A duplicate run
# of the same chunk, or one queued before a verdict downgrade cleared the
# pending offset, updates nothing and inserts no entity: the same role
# embedding IS NULL plays for analyse_content.
SQL_APPEND_CHUNK = """
    UPDATE content_items
    SET translated_text = CASE
            WHEN translated_text IS NULL OR translated_text = '' THEN $2
            ELSE translated_text || chr(10) || $2
        END,
        translation_pending_from  = $3::integer,
        translation_pending_since = CASE WHEN $3::integer IS NULL THEN NULL ELSE $5::timestamptz END,
        entity_minhash = CASE WHEN $3::integer IS NULL THEN $6::bigint[] ELSE entity_minhash END,
        updated_at = $5::timestamptz
    WHERE id = $1
      AND translation_pending_from = $4
      AND content_quality = 'good'
"""

# A jsonb parameter is the object, never JSON text (ADR 0012).
_LABELS: dict[str, str] = {"classification": "OPEN", "domain": "osint", "owner_org": "anveshak"}
_CLASSIFICATION_KEYS = ("classification", "domain", "owner_org")


def entity_labels(item_labels: dict | None) -> dict[str, str]:
    """Labels for an entity extracted from an item: the item's classification.

    A phone number from a RESTRICTED dark-web page is RESTRICTED. A key the
    item lacks falls back to the OPEN default, which every writer sets anyway.
    """
    item_labels = item_labels or {}
    return {key: item_labels.get(key, _LABELS[key]) for key in _CLASSIFICATION_KEYS}


# ---------------------------------------------------------------------------
# Template loading
# ---------------------------------------------------------------------------


async def load_templates_for_topic(
    conn,
    topic_id: str,
) -> list[ScamTemplate]:
    """Load scam templates from DB for a topic.

    If topic has linked templates (via topic_templates), return only those.
    Otherwise return all builtin templates as fallback.
    """
    rows = await conn.fetch(SQL_GET_TEMPLATES_FOR_TOPIC, topic_id)

    if not rows:
        return list(BUILTIN_TEMPLATES)

    # Check if any templates are explicitly linked
    linked = [r for r in rows if r["is_linked"]]
    source_rows = linked if linked else rows

    templates = []
    for r in source_rows:
        templates.append(
            ScamTemplate(
                name=r["name"],
                display=r["display"],
                category=r["category"],
                keywords=list(r["keywords"] or []),
                min_keyword_hits=r["min_keyword_hits"],
                expected_identifiers=list(r["expected_identifiers"] or []),
                severity=r["severity"],
                reference_embedding=(
                    list(r["reference_embedding"]) if r["reference_embedding"] else None
                ),
                legal_sections=list(r["legal_sections"] or []),
            )
        )

    return templates if templates else list(BUILTIN_TEMPLATES)


# ---------------------------------------------------------------------------
# ARQ job
# ---------------------------------------------------------------------------


async def analyse_content(ctx: dict, content_item_id: str) -> None:
    """NLP pipeline: langdetect → translate → spaCy NER → sentence embedding → DB.

    For non-English articles (zh, hi, ar, ur, ru):
      1. Detects language via langdetect
      2. Translates clean_text → English via NLLB-200 (stored as translated_text)
      3. Runs English NER on translated text — entities come out in English
      4. Embeds translated text — all vectors in English semantic space
      5. Writes embedding, language, translated_text, translation_model to content_items

    For English articles: translation step is skipped; clean_text used directly.

    Criteria 1.11–1.16.
    """
    import time as _time

    _t0 = _time.monotonic()

    db_pool: asyncpg.Pool = ctx["db_pool"]

    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(SQL_GET_CONTENT, content_item_id)

    if not row:
        log.warning("analyst.content_not_found", content_item_id=content_item_id)
        analyst_nlp_jobs_total.labels(status="failed").inc()
        return

    # A second job for an analysed item would repeat translation, NER and
    # embedding, and insert its entities again (#70).
    if row["already_analysed"]:
        log.info("analyst.content_already_analysed", content_item_id=content_item_id)
        analyst_nlp_jobs_total.labels(status="duplicate").inc()
        return

    clean_text: str = row["clean_text"]

    # The verdict was decided at insert by anveshak.quality.classify, and the
    # analyst trusts it rather than judging the text a second time (ADR 0011).
    # Nothing is derived from a low_quality item, so every reader of
    # embeddings, entities and clusters is clean without a filter of its own.
    if row["content_quality"] == "low_quality":
        log.info(
            "analyst.content_skipped_quality",
            content_item_id=content_item_id,
            text_len=len(clean_text),
            gate=row["quality_gate"],
        )
        analyst_nlp_jobs_total.labels(status="skipped").inc()
        analyst_content_skipped_quality_total.labels(gate=row["quality_gate"]).inc()
        return

    try:
        # --- Step 1: Language detection (criteria 1.12, 1.13) ---
        lang = detect_language(clean_text)

        # --- Step 2: Translation (non-English → English) ---
        translated_text: str | None = None
        translation_model_used: str | None = None

        # Offset in clean_text the next chunk starts at, when one is left.
        pending_from: int | None = None

        if settings.translation_enabled and needs_translation(lang):
            # translate_to_english is blocking torch inference. Calling it
            # directly freezes the worker's event loop, which also disables
            # ARQ's job_timeout (asyncio.wait_for needs the loop to tick), so
            # a slow translation hangs the whole worker instead of timing out.
            # Only the first chunk is translated here, so this job stays well
            # inside job_timeout; translate_chunk translates the rest.
            translation = await asyncio.to_thread(
                translate_to_english, clean_text, lang, max_chars=chunk_budget(0)
            )
            translated_text = translation.text if translation else None
            if translation is not None:
                pending_from = next_offset(
                    clean_text, translation.consumed_chars, content_item_id=content_item_id
                )
            if translated_text:
                translation_model_used = settings.translation_model
                log.info(
                    "analyst.translated",
                    content_item_id=content_item_id,
                    src_lang=lang,
                    model=translation_model_used,
                )
            else:
                # Translation failed — fall back to original text and warn
                log.warning(
                    "analyst.translation_failed_fallback",
                    content_item_id=content_item_id,
                    lang=lang,
                )

        # work_text: what NER and embedding operate on.
        # Use English translation if available; fall back to original.
        work_text = translated_text if translated_text else clean_text

        # --- Step 3: NER on work_text (English after translation) (criteria 1.14) ---
        # Always use English model when work_text is the translated version.
        nlp_lang = "en" if translated_text else lang
        if is_model_loaded(nlp_lang):
            entities = parse_entities(work_text, nlp_lang)
        else:
            log.error(
                "analyst.ner_unavailable",
                lang=nlp_lang,
                content_item_id=content_item_id,
                hint=f"spaCy model for '{nlp_lang}' not loaded — NER skipped",
            )
            entities = []

        # --- Step 4: Embedding on work_text (English semantic space) (criteria 1.15) ---
        embedding = encode_text(work_text)
        # pgvector expects "[x1,x2,...]" string when using $1::vector cast in asyncpg
        embedding_str = "[" + ",".join(f"{x:.8f}" for x in embedding) + "]"

        # --- Step 4a: Topic relevance score ---
        topic_query_emb = build_topic_query_embedding(
            row["topic_name"],
            list(row["topic_keywords"] or []),
        )
        relevance_score = compute_topic_relevance(embedding, topic_query_emb)
        analyst_relevance_score.observe(relevance_score)

        # --- Step 4b: Sentiment + keyword extraction (CPU-only, no extra ML) ---
        sentiment = analyse_sentiment(work_text)
        kw_results = extract_keywords(work_text, language="en", max_keywords=10)

        # Merged into the stored labels by SQL_UPDATE_CONTENT_NLP. The
        # classification, domain and owner_org belong to the writer, which
        # knew the source; a dark-web item stays RESTRICTED.
        labels_dict = {
            "sentiment": {
                "compound": sentiment.compound,
                "positive": sentiment.positive,
                "negative": sentiment.negative,
                "neutral": sentiment.neutral,
            },
            "keywords": [kw.keyword for kw in kw_results],
        }

        # --- Concern taxonomy (#36) ---
        # A filter facet, never an ordering key. Stored in labels because it
        # is read one row at a time alongside that row's other metadata,
        # which is the criterion for labels rather than a column.
        # Enrichment: a failure here must not lose the analysed item.
        try:
            concern_scores = score_against_taxonomy(work_text)
            if concern_scores:
                labels_dict["concern"] = concern_scores
        except Exception as exc:
            log.warning(
                "analyse.concern_scoring_failed",
                content_item_id=content_item_id,
                error=str(exc),
            )

        now = datetime.now(UTC)

        # --- Step 4c: Entity MinHash fingerprint for clustering boost ---
        entity_texts = [ent.entity_text for ent in entities]
        minhash = compute_entity_minhash(entity_texts, settings.minhash_num_perm)

        # --- Step 4d: Engine C — Identifier extraction (regex, <5ms) ---
        identifier_matches: list = []
        if settings.identifier_extraction_enabled:
            platform = row["platform"] or ""
            # The whole source text, not only the translated first chunk. The
            # translation adds only what needs an English context word.
            identifier_matches = extract_identifiers_from(clean_text, translated_text, platform)
            if identifier_matches:
                analyst_identifiers_extracted_total.inc(len(identifier_matches))

        # --- Step 4e: Engine C — Scam template matching ---
        # W1 fix: guard on identifier_extraction_enabled, not truthy check
        # W2 fix: load templates inside Step 5 connection to avoid nested pool.acquire
        template_match = None
        active_templates: list = []

        # Serialize labels AFTER all enrichment (sentiment, keywords, Engine C template)
        # (template match applied inside transaction block below)

        # --- Step 5: Write to DB (criteria 1.16) ---
        async with db_pool.acquire() as conn:
            # Load templates using this connection (avoids nested pool.acquire — W2)
            if settings.template_matching_enabled and settings.identifier_extraction_enabled:
                active_templates = await load_templates_for_topic(
                    conn,
                    row["topic_id"],
                )
                content_kw_set = {kw.keyword for kw in kw_results}
                id_type_set = {m.identifier_type for m in identifier_matches}
                template_match = match_templates(
                    content_kw_set,
                    id_type_set,
                    embedding,
                    active_templates,
                )

            if template_match:
                analyst_template_matches_total.labels(
                    template_name=template_match.template_name,
                ).inc()
                labels_dict["scam_template"] = template_match.template_name
                labels_dict["template_confidence"] = template_match.confidence
                labels_dict["matched_keywords"] = template_match.matched_keywords
                id_by_type: dict[str, list[str]] = {}
                for m in identifier_matches:
                    id_by_type.setdefault(m.identifier_type, []).append(m.normalized_value)
                labels_dict["extracted_identifiers"] = id_by_type

            async with conn.transaction():
                update_status = await conn.execute(
                    SQL_UPDATE_CONTENT_NLP,
                    embedding_str,
                    lang,
                    translated_text,
                    translation_model_used,
                    labels_dict,
                    now,
                    relevance_score,
                    content_item_id,
                    minhash,
                    pending_from,
                )
                # Another job wrote this item between the read and here, so
                # its entities are already in and these would duplicate them;
                # or the item was downgraded to low_quality meanwhile.
                lost_race = update_status == "UPDATE 0"
                derived_labels = entity_labels(row.get("item_labels"))
                for ent in [] if lost_race else entities:
                    await conn.execute(
                        SQL_INSERT_ENTITY,
                        str(uuid.uuid4()),
                        content_item_id,
                        ent.entity_type,
                        ent.entity_text,
                        ent.confidence,
                        ent.language,
                        now,
                        derived_labels,
                    )
                # Engine C: insert identifier matches as extracted_entities
                for id_match in [] if lost_race else identifier_matches:
                    await conn.execute(
                        SQL_INSERT_ENTITY,
                        str(uuid.uuid4()),
                        content_item_id,
                        id_match.identifier_type,
                        id_match.normalized_value,
                        id_match.confidence,
                        lang,
                        now,
                        derived_labels,
                    )

        if lost_race:
            log.info("analyst.content_already_analysed", content_item_id=content_item_id)
            analyst_nlp_jobs_total.labels(status="duplicate").inc()
            return

        # --- Step 5a: Geocode location entities (non-critical, fail-open) ---
        try:
            redis_conn = ctx.get("redis")
            geocoded_count = await geocode_and_store(entities, db_pool, redis_conn)
            if geocoded_count:
                log.info(
                    "analyst.geocoded_locations",
                    content_item_id=content_item_id,
                    count=geocoded_count,
                )
        except Exception:
            log.warning(
                "analyst.geocoding_failed",
                content_item_id=content_item_id,
                exc_info=True,
            )

        # Check keyword alert rules (non-critical, fail-open)
        await check_keyword_alerts(db_pool, content_item_id, row["topic_id"], clean_text)

        if pending_from is not None:
            await _enqueue_next_chunk(ctx, content_item_id, pending_from)

        analyst_nlp_jobs_total.labels(status="success").inc()
        analyst_embedding_completed_total.inc()
        analyst_nlp_duration_seconds.observe(_time.monotonic() - _t0)
        log.info(
            "analyst.content_analysed",
            content_item_id=content_item_id,
            language=lang,
            translated=translated_text is not None,
            translation_pending_from=pending_from,
            entities=len(entities),
            topic_relevance_score=round(relevance_score, 4),
        )
    except Exception:
        analyst_nlp_jobs_total.labels(status="failed").inc()
        raise


async def _enqueue_next_chunk(ctx: dict, content_item_id: str, offset: int) -> None:
    """Enqueue translate_chunk for the item from offset, fail-open.

    A lost enqueue leaves the item pending, and the scheduler's sweep
    re-enqueues it once translation_pending_resweep_s has passed.
    """
    try:
        await enqueue_translate_chunk(ctx["redis"], content_item_id, offset)
    except Exception as exc:
        log.warning(
            "translation.chunk_enqueue_failed",
            content_item_id=content_item_id,
            offset=offset,
            error=str(exc),
        )


async def _abandon_chunk(
    db_pool: asyncpg.Pool, content_item_id: str, offset: int, reason: str
) -> None:
    """Complete the item with the translation it has (fail-open).

    The item is clustered on a shorter translation rather than held out.
    """
    async with db_pool.acquire() as conn:
        finished = await finish_translation(conn, content_item_id, offset, datetime.now(UTC))
    log.warning(
        "translation.chunk_abandoned",
        content_item_id=content_item_id,
        offset=offset,
        reason=reason,
        completed=finished,
    )


async def translate_chunk(ctx: dict, content_item_id: str, offset: int) -> None:
    """Translate the next chunk of a long item and add what it names.

    analyse_content translates the first translation_max_chars of an item and,
    when text is left, enqueues this job from the offset it stopped at. Each
    run translates one chunk, appends it to translated_text, stores the
    entities NER finds in it and geocodes their locations, then enqueues the
    next chunk or marks the item complete. On completion the entity MinHash is
    recomputed over every entity of the item, and the item becomes visible to
    clustering, signals and RAG, so it is clustered once, on its whole text.

    Head-only by design: the embedding (MiniLM reads 256 word pieces, which
    the first chunk already fills), topic relevance, VADER sentiment, YAKE
    keywords, the concern score and template matching all come from the first
    chunk. Identifiers come from the whole source text in analyse_content.

    A chunk that fails or runs past translation_chunk_timeout_s is not
    retried: on CPU the timeout would repeat. The item is completed with the
    translation it has, and translation.chunk_abandoned says so. A timed-out
    translation keeps running in its thread until torch returns; the timeout
    bounds the job, not the thread (ADR 0007 decision 7).
    """
    db_pool: asyncpg.Pool = ctx["db_pool"]
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(SQL_GET_CHUNK_STATE, content_item_id)

    if row is None or row["content_quality"] != "good" or row["translation_pending_from"] != offset:
        log.info(
            "translation.chunk_stale",
            content_item_id=content_item_id,
            offset=offset,
            pending_from=row["translation_pending_from"] if row else None,
            content_quality=row["content_quality"] if row else None,
            reason="item missing, not good, or no longer pending at this offset",
        )
        return

    clean_text: str = row["clean_text"]
    lang: str = row["language"]
    try:
        translation = await asyncio.wait_for(
            asyncio.to_thread(
                translate_to_english,
                clean_text[offset:],
                lang,
                max_chars=chunk_budget(offset),
            ),
            timeout=settings.translation_chunk_timeout_s,
        )
    except TimeoutError:
        await _abandon_chunk(
            db_pool,
            content_item_id,
            offset,
            reason=f"translation ran past {settings.translation_chunk_timeout_s}s",
        )
        return
    if translation is None or translation.consumed_chars <= 0:
        await _abandon_chunk(db_pool, content_item_id, offset, reason="translation failed")
        return

    if is_model_loaded("en"):
        entities = parse_entities(translation.text, "en")
    else:
        log.error(
            "analyst.ner_unavailable",
            lang="en",
            content_item_id=content_item_id,
            hint="spaCy model for 'en' not loaded, NER skipped for this chunk",
        )
        entities = []

    following = next_offset(
        clean_text, offset + translation.consumed_chars, content_item_id=content_item_id
    )
    now = datetime.now(UTC)
    derived_labels = entity_labels(row.get("item_labels"))
    async with db_pool.acquire() as conn:
        async with conn.transaction():
            minhash = None
            if following is None:
                # The fingerprint of the whole item: every NER entity already
                # stored plus this chunk's, written in the same UPDATE that
                # makes the item visible to clustering.
                minhash = await item_minhash(
                    conn, content_item_id, also=[e.entity_text for e in entities]
                )
            status = await conn.execute(
                SQL_APPEND_CHUNK,
                content_item_id,
                translation.text,
                following,
                offset,
                now,
                minhash,
            )
            appended = status == "UPDATE 1"
            for ent in entities if appended else []:
                await conn.execute(
                    SQL_INSERT_ENTITY,
                    str(uuid.uuid4()),
                    content_item_id,
                    ent.entity_type,
                    ent.entity_text,
                    ent.confidence,
                    ent.language,
                    now,
                    derived_labels,
                )

    if not appended:
        log.info(
            "translation.chunk_stale",
            content_item_id=content_item_id,
            offset=offset,
            reason="item changed while the chunk was translated",
        )
        return

    try:
        await geocode_and_store(entities, db_pool, ctx.get("redis"))
    except Exception:
        log.warning("analyst.geocoding_failed", content_item_id=content_item_id, exc_info=True)

    log.info(
        "translation.chunk_done",
        content_item_id=content_item_id,
        offset=offset,
        consumed_chars=translation.consumed_chars,
        next_offset=following,
        entities=len(entities),
        total_chars=len(clean_text),
    )
    if following is not None:
        await _enqueue_next_chunk(ctx, content_item_id, following)


# ---------------------------------------------------------------------------
# Phase 2 ARQ jobs
# ---------------------------------------------------------------------------


def _live_pass_skipped(job: str, reference_time: str | None) -> bool:
    """True when this dispatch is a live pass on a deployment running a Replay.

    A cron dispatch carries no reference time, and that is what identifies it.
    On a Replay host it would write detection output dated today beside stages
    dated months ago, so it is skipped and says so. A stage's own dispatch
    carries a reference time and always runs. See issue #47.
    """
    if reference_time is not None:
        return False
    suspended = live_detection_suspended()
    if suspended is None:
        return False
    log.info("jobs.live_pass_skipped", job=job, reason=suspended)
    return True


async def run_clustering(ctx: dict, topic_id: str, reference_time: str | None = None) -> None:
    """Leiden clustering for a topic (criteria 2.1–2.5).

    Creates/updates narrative_clusters rows and enqueues label generation
    for each cluster formed. Also enqueues cross-verification boost (7.1)
    so the feedback loop fires immediately after fresh clusters exist.

    reference_time is an ISO-8601 timestamp with an offset, supplied by a
    Replay stage and refused unless VIRTUAL_CLOCK_ENABLED is on. Omitted on
    every live dispatch. See ADR 0003.
    """
    db_pool: asyncpg.Pool = ctx["db_pool"]
    reference = parse_reference_time(reference_time)
    cluster_ids = await _run_clustering(topic_id, db_pool, reference_time=reference)

    from arq import create_pool

    redis = await create_pool(WorkerSettings.redis_settings)

    # Enqueue label generation only for stale/new clusters (criteria 2.6, P3)
    from .labeller import check_label_staleness

    for cluster_id in cluster_ids:
        if await check_label_staleness(cluster_id, db_pool):
            await redis.enqueue_job(
                "generate_cluster_label", cluster_id, _queue_name=ANALYST_CONTROL_QUEUE
            )

    # Stance and hostility (#28). Chained here rather than run at ingest,
    # because stance needs a target and the target is the cluster label,
    # which does not exist until this job has run.
    for cluster_id in cluster_ids:
        await redis.enqueue_job(
            "score_cluster_stance", cluster_id, _queue_name=ANALYST_CONTROL_QUEUE
        )

    # Enqueue cross-verification boost for this topic (7.1)
    if cluster_ids:
        # The stage's reference time travels with the chained job, or the
        # boost it writes would be audit-logged on the day of the Replay.
        await redis.enqueue_job(
            "run_cross_verification",
            topic_id,
            reference_time,
            _queue_name=ANALYST_CONTROL_QUEUE,
        )
        # Situation Binding (#60) reads the membership this pass just wrote,
        # so it is chained here rather than run on a timer.
        await redis.enqueue_job(
            "bind_situations_job",
            topic_id,
            reference_time,
            _queue_name=ANALYST_CONTROL_QUEUE,
        )

    analyst_clusters_created_total.labels(topic_id=topic_id).inc(len(cluster_ids))
    log.info("jobs.run_clustering.done", topic_id=topic_id, clusters=len(cluster_ids))


async def score_cluster_stance(ctx: dict, cluster_id: str) -> None:
    """Score stance and hostility for one cluster (#28).

    Additive enrichment: a failure here leaves the cluster and its signals
    intact and the timeline simply has less to draw, so it never propagates.
    """
    db_pool: asyncpg.Pool = ctx["db_pool"]
    try:
        scored = await score_cluster(db_pool, cluster_id)
    except Exception as exc:
        log.warning("jobs.score_cluster_stance.failed", cluster_id=cluster_id, error=str(exc))
        return
    log.info("jobs.score_cluster_stance.done", cluster_id=cluster_id, items_scored=scored)


async def detect_candidate_topics_job(ctx: dict, reference_time: str | None = None) -> int:
    """Surface narratives forming inside a Watch Space (#26).

    Proposes only. Nothing is monitored until an analyst accepts, so this job
    never creates a Topic. reference_time is a Replay stage's clock, omitted
    on every live dispatch. See ADR 0003.
    """
    db_pool: asyncpg.Pool = ctx["db_pool"]
    if _live_pass_skipped("detect_candidate_topics", reference_time):
        return 0
    written = await detect_candidate_topics(
        db_pool, reference_time=parse_reference_time(reference_time)
    )
    log.info("jobs.detect_candidate_topics.done", candidates=written)
    return written


async def bind_situations_job(ctx: dict, topic_id: str, reference_time: str | None = None) -> int:
    """Bind a Topic's Narrative Clusters into Situations (#60). See ADR 0008.

    Chained after clustering. reference_time is a Replay stage's clock, so the
    rows it writes are dated with the stage rather than the day of the Replay.
    """
    db_pool: asyncpg.Pool = ctx["db_pool"]
    situation_ids = await bind_situations(
        db_pool, topic_id, reference_time=parse_reference_time(reference_time)
    )
    # Naming (#62) is its own job: an LLM call must not hold up binding, and
    # an ordinary pass queues nothing, because a name is frozen until
    # membership turns over.
    # Fail-open: binding has already committed, and a Situation left unnamed
    # by a failed enqueue is queued again on the next pass.
    try:
        await enqueue_due_namings(db_pool, ctx["redis"], topic_id, reference_time=reference_time)
    except Exception as exc:
        log.warning("jobs.bind_situations.naming_enqueue_failed", topic_id=topic_id, error=str(exc))
    return len(situation_ids)


async def name_situation_job(
    ctx: dict,
    situation_id: str,
    reference_time: str | None = None,
    requested_by_analyst: bool = False,
) -> str | None:
    """Name a Situation once over its full membership (#62). See ADR 0008.

    Queued by a binding pass for an unnamed Situation or one whose membership
    has turned over, and by the API when an analyst asks for a new name. A
    failed or invalid model answer leaves the Situation as it was, with a
    WARNING, and is never retried with a fallback name.
    """
    db_pool: asyncpg.Pool = ctx["db_pool"]
    return await name_situation(
        db_pool,
        situation_id,
        reference_time=parse_reference_time(reference_time),
        requested_by_analyst=requested_by_analyst,
    )


async def confirm_mobilization_job(ctx: dict, content_item_ids: list[str]) -> int:
    """Confirm lexicon-flagged mobilization candidates (#34).

    A background job by construction. Never called from a request path, and
    a no-op while MOBILIZATION_CONFIRM_ENABLED is off.
    """
    db_pool: asyncpg.Pool = ctx["db_pool"]
    confirmed = await confirm_candidates(db_pool, content_item_ids)
    log.info("jobs.confirm_mobilization.done", confirmed=confirmed)
    return confirmed


async def generate_cluster_label(ctx: dict, cluster_id: str) -> None:
    """Generate and persist an Ollama-powered label for a cluster (criteria 2.6–2.8)."""
    db_pool: asyncpg.Pool = ctx["db_pool"]
    label = await generate_label_for_cluster(cluster_id, db_pool)
    log.info("jobs.generate_cluster_label.done", cluster_id=cluster_id, label=label)


async def update_source_credibility(ctx: dict, reference_time: str | None = None) -> None:
    """Auto-update source credibility scores based on deepfake amplification (criteria 2.21–2.24).

    reference_time is a Replay stage's clock, omitted on every live dispatch.
    See ADR 0003.
    """
    db_pool: asyncpg.Pool = ctx["db_pool"]
    if _live_pass_skipped("update_source_credibility", reference_time):
        return
    await run_credibility_update(db_pool, reference_time=parse_reference_time(reference_time))
    log.info("jobs.update_source_credibility.done")


async def backfill_topic_job(ctx: dict, topic_id: str) -> None:
    """Backfill historically relevant content_items into a new topic (criterion 2.9).

    Embeds topic keywords and performs pgvector cosine search over the entire
    corpus.  Matching items are inserted into topic_content_items.
    Safe to re-run — ON CONFLICT DO NOTHING.
    """
    db_pool: asyncpg.Pool = ctx["db_pool"]
    inserted = await _backfill_topic(topic_id, db_pool)
    log.info("jobs.backfill_topic.done", topic_id=topic_id, inserted=inserted)


# ---------------------------------------------------------------------------
# Phase 7 ARQ jobs — M1 credibility hardening
# ---------------------------------------------------------------------------


async def run_cross_verification(
    ctx: dict, topic_id: str, reference_time: str | None = None
) -> None:
    """Boost credibility of high-credibility sources confirmed by multi-platform clusters (7.1).

    Enqueued by run_clustering — not a cron. Scoped to a single topic_id so
    only the relevant cluster data is queried. reference_time arrives from the
    run_clustering job that chained this one. See ADR 0003.
    """
    db_pool: asyncpg.Pool = ctx["db_pool"]
    updated = await run_cross_verification_update(
        db_pool, topic_id, reference_time=parse_reference_time(reference_time)
    )
    log.info("jobs.run_cross_verification.done", topic_id=topic_id, updated=updated)


async def run_contradiction_scoring(ctx: dict, reference_time: str | None = None) -> None:
    """Daily global pass: reduce credibility for sources with high noise-item ratio (7.2).

    Registered as an ARQ cron job — runs once per day at 02:00 UTC, and
    dispatchable by a Replay stage with a reference_time. See ADR 0003.
    """
    db_pool: asyncpg.Pool = ctx["db_pool"]
    if _live_pass_skipped("run_contradiction_scoring", reference_time):
        return
    updated = await run_contradiction_update(
        db_pool, reference_time=parse_reference_time(reference_time)
    )
    log.info("jobs.run_contradiction_scoring.done", updated=updated)


async def backfill_all_topics(ctx: dict) -> None:
    """Periodic backfill for all active topics (replaces backfill_loop in main.py).

    Registered as an ARQ cron job — runs every 6 hours.
    """
    db_pool: asyncpg.Pool = ctx["db_pool"]
    async with db_pool.acquire() as conn:
        rows = await conn.fetch("SELECT id FROM topics WHERE status = 'active'")
    for row in rows:
        try:
            inserted = await _backfill_topic(row["id"], db_pool)
            if inserted:
                log.info("jobs.backfill_all.topic_done", topic_id=row["id"], inserted=inserted)
        except Exception as exc:
            log.warning("jobs.backfill_all.topic_failed", topic_id=row["id"], error=str(exc))


# ---------------------------------------------------------------------------
# One-time backfill: score existing content items that have embeddings but
# no topic_relevance_score (populated after migration 009).
# ---------------------------------------------------------------------------

SQL_UNSCORED_ITEMS_BY_TOPIC = """
    SELECT ci.id, ci.embedding::text AS embedding_text, ci.topic_id,
           t.name AS topic_name, t.keywords AS topic_keywords
    FROM content_items ci
    JOIN topics t ON ci.topic_id = t.id
    WHERE ci.embedding IS NOT NULL
      AND ci.topic_relevance_score IS NULL
    ORDER BY ci.topic_id, ci.captured_at ASC
    LIMIT $1
"""

SQL_UPDATE_RELEVANCE_SCORE = """
    UPDATE content_items SET topic_relevance_score = $1, updated_at = $2
    WHERE id = $3
"""


async def backfill_relevance_scores(ctx: dict) -> None:
    """One-time job: compute topic_relevance_score for existing content items.

    Groups by topic_id to compute each topic query embedding once.
    Processes in batches of 500 to avoid OOM.
    """
    db_pool: asyncpg.Pool = ctx["db_pool"]
    batch_size = 500
    total_scored = 0

    async with db_pool.acquire() as conn:
        rows = await conn.fetch(SQL_UNSCORED_ITEMS_BY_TOPIC, batch_size)

    if not rows:
        log.info("backfill_relevance.nothing_to_score")
        return

    # Cache topic query embeddings to avoid recomputing per item
    topic_cache: dict[str, list[float]] = {}
    now = datetime.now(UTC)

    async with db_pool.acquire() as conn:
        async with conn.transaction():
            for row in rows:
                tid = row["topic_id"]
                if tid not in topic_cache:
                    topic_cache[tid] = build_topic_query_embedding(
                        row["topic_name"],
                        list(row["topic_keywords"] or []),
                    )

                from .clustering import _parse_pgvector

                content_vec = _parse_pgvector(row["embedding_text"]).tolist()
                score = compute_topic_relevance(content_vec, topic_cache[tid])

                await conn.execute(
                    SQL_UPDATE_RELEVANCE_SCORE,
                    score,
                    now,
                    row["id"],
                )
                total_scored += 1

    log.info("backfill_relevance.done", scored=total_scored)

    # If there are more items, re-enqueue self
    if total_scored >= batch_size:
        from arq import create_pool

        redis = await create_pool(WorkerSettings.redis_settings)
        await redis.enqueue_job("backfill_relevance_scores", _queue_name=ANALYST_CONTROL_QUEUE)
        log.info("backfill_relevance.re_enqueued", reason="more items remaining")


# ---------------------------------------------------------------------------
# ARQ worker lifecycle
# ---------------------------------------------------------------------------


async def _start_worker(ctx: dict, *, queue_name: str, service: str) -> None:
    """What both analyst workers do at startup, after loading their models."""
    # A disabled or degraded feature explains itself at startup. Without this,
    # local inference and a refused cloud configuration look identical.
    provider_settings = LLMProviderSettings()
    log_provider_startup(provider_settings, service=service)
    log_clock_startup(ClockSettings(), service=service)
    log_confirmation_startup(llm_provider=resolve_provider(provider_settings))
    # The counters below live in this process, so this process serves them.
    # The scheduler's /metrics is a different process and never sees them (#70).
    start_http_server(settings.metrics_port, registry=METRICS_REGISTRY)
    log.info("analyst_worker.metrics_server_started", port=settings.metrics_port)
    # 8A.19 - expired and failed jobs counted and logged (#70)
    observe_arq_outcomes(
        queue_name,
        expired_counter=arq_jobs_expired_total,
        failed_counter=arq_jobs_failed_total,
    )
    log.info("analyst_worker.ready", queue=queue_name)


async def on_startup(ctx: dict) -> None:
    from anveshak.db import create_db_pool

    ctx["db_pool"] = await create_db_pool(settings.postgres_url)
    # criteria 1.17, 1.18: models loaded ONCE at startup
    load_models()
    load_encoder()
    await _start_worker(ctx, queue_name=WorkerSettings.queue_name, service="analyst-worker")


async def on_control_startup(ctx: dict) -> None:
    from anveshak.db import create_db_pool

    ctx["db_pool"] = await create_db_pool(settings.postgres_url)
    # Topic query embeddings (backfill, relevance) need the encoder. No control
    # job runs NER or translation, so spaCy and NLLB stay out of this process.
    # Stance and hostility load lazily on the first score_cluster_stance.
    load_encoder()
    await _start_worker(
        ctx, queue_name=ControlWorkerSettings.queue_name, service="analyst-control-worker"
    )
    # A migration may have cleared geocodes for re-resolution (007 did). The
    # hourly cron would refill them; this does it now. The fixed id keeps a
    # restarting worker from queueing copies.
    try:
        await ctx["redis"].enqueue_job(
            "backfill_geocoding",
            _job_id="backfill_geocoding:startup",
            _queue_name=ANALYST_CONTROL_QUEUE,
        )
    except Exception:
        log.warning("geocoding_backfill.startup_enqueue_failed", exc_info=True)


async def on_shutdown(ctx: dict) -> None:
    await ctx["db_pool"].close()
    log.info("analyst_worker.stopped")


class WorkerSettings:
    """Content analysis. Entry point: arq anveshak.analyst.jobs.WorkerSettings"""

    # Isolated queue: avoids cross-worker job theft. analyse_content only, so
    # its throughput is never one slow LLM call away from zero (#70).
    queue_name = ANALYST_QUEUE

    functions = [
        # 8C.1 - NLP: transient DB/embedding errors. Retry is safe because the
        # UPDATE only writes an unanalysed item. Enqueued under a per-item job
        # id (#70). No result is kept, so the id frees once the job finishes.
        # An expired job's result is kept by the worker-level keep_result, so
        # the orphan sweep can re-queue that item only after an hour.
        arq.func(analyse_content, max_tries=3, keep_result=0),
        # One chunk of a long item's translation. Not retried: a timeout on
        # CPU would repeat, and a failure completes the item with what it has
        # (ADR 0007 decision 7). The sweep re-enqueues a lost one. No result
        # is kept, so the per-item, per-offset job id frees once it finishes.
        arq.func(translate_chunk, max_tries=1, keep_result=0),
    ]
    cron_jobs: list = []
    on_startup = on_startup
    on_shutdown = on_shutdown
    redis_settings = RedisSettings.from_dsn(settings.redis_url)
    max_jobs = settings.analyst_max_jobs
    job_timeout = 300  # increased from 180s - translation adds ~30s per article on CPU
    # ARQ's default is 3600s, so a wedged worker stays "healthy" for an hour.
    # The container healthcheck reads this key's presence, so the interval is
    # also the detection window for a frozen event loop.
    health_check_interval = 30
    keep_result = 3600  # 8C.6 - keep results 1h for UI polling


class ControlWorkerSettings:
    """Every analyst job but content analysis, and every analyst cron (#70).

    Entry point: arq anveshak.analyst.jobs.ControlWorkerSettings
    """

    queue_name = ANALYST_CONTROL_QUEUE

    functions = [
        # 8C.2 — Clustering: deterministic; retry safe
        arq.func(run_clustering, max_tries=2),
        # 8C.3 — Label generation: Ollama may need warm-up; allow 3 attempts
        arq.func(generate_cluster_label, max_tries=3),
        # 8C.x — Stance and hostility: model inference may need warm-up
        arq.func(score_cluster_stance, max_tries=2),
        # 8C.x — Candidate Topic detection: read-mostly, retry safe
        arq.func(detect_candidate_topics_job, max_tries=2),
        # 8C.x — Mobilization confirmation: bounded candidate set, retry safe
        arq.func(confirm_mobilization_job, max_tries=2),
        update_source_credibility,
        backfill_topic_job,
        backfill_all_topics,
        arq.func(run_cross_verification, max_tries=2),
        # #60 - Situation Binding: one transaction per Topic, retry safe
        arq.func(bind_situations_job, max_tries=2),
        # #62 - Situation naming: one LLM call; a failure is logged and left
        # for the next binding pass, so ARQ does not retry it. No result is
        # kept, so the per-Situation job id frees once the job finishes.
        arq.func(name_situation_job, max_tries=1, keep_result=0),
        backfill_relevance_scores,
        arq.func(suggest_source_types_job, max_tries=2),
        arq.func(backfill_geocoding, max_tries=2),
    ]
    cron_jobs = [
        # Every cron names its minute: arq reads an unset minute as every
        # minute, so hour={2} alone ran 60 times a day (#70).
        arq.cron(run_contradiction_scoring, hour={2}, minute={0}),  # 7.2 - daily at 02:00 UTC
        arq.cron(update_source_credibility, hour={3}, minute={0}),  # 2.21 - daily at 03:00 UTC
        arq.cron(backfill_all_topics, hour={0, 6, 12, 18}, minute={0}),  # 2.9 - every 6 hours
        # #26 — Candidate Topic detection. Hourly rather than per-clustering
        # run, because the persistence gate counts detection passes and a
        # per-run cadence would let a spike clear it within one busy hour.
        arq.cron(detect_candidate_topics_job, minute={7}),
        # Geocodes location names that have no coordinates yet: a geocode that
        # failed open during analysis, or one a migration cleared. Hourly,
        # since with nothing to do a run is one query.
        arq.cron(backfill_geocoding, minute={23}),
    ]
    on_startup = on_control_startup
    on_shutdown = on_shutdown
    redis_settings = RedisSettings.from_dsn(settings.redis_url)
    max_jobs = settings.analyst_control_max_jobs
    # Situation naming and label generation wait on CPU Ollama.
    job_timeout = 300
    health_check_interval = 30
    keep_result = 3600  # 8C.6 - keep results 1h for UI polling
