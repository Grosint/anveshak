"""ARQ job definitions — Social service (M3).

WorkerSettings is the entry point for `arq anveshak.social.jobs.WorkerSettings`.

poll_social_topic: polls all enabled adapters for a given topic.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import asyncpg
import structlog
from anveshak.jobs.observer import observe_arq_outcomes
from anveshak.logging import configure_logging
from anveshak.source_health import HealthOutcome, record_outcome
from anveshak.tracing import configure_tracing
from prometheus_client import start_http_server

configure_logging("social-worker")
configure_tracing("social-worker")
from arq import ArqRedis
from arq.connections import RedisSettings

from .adapters.base import AdapterAuthError, AdapterDegradedError, AdapterRateLimitError
from .circuit_breaker import AdapterCircuitBreaker
from .ingest import ingest_raw_item
from .metrics import REGISTRY as METRICS_REGISTRY
from .metrics import (
    arq_jobs_expired_total,
    arq_jobs_failed_total,
    social_api_calls_total,
    social_poll_duration_seconds,
    social_rate_limit_total,
)
from .settings import settings

log = structlog.get_logger(__name__)

# ---------------------------------------------------------------------------
# SQL
# ---------------------------------------------------------------------------

SQL_GET_ACTIVE_TOPICS = """
    SELECT id, keywords
    FROM topics
    WHERE status = 'active'
"""

SQL_GET_SOURCES_FOR_PLATFORM = """
    SELECT s.id, s.url_or_handle, s.credibility_score
    FROM sources s
    JOIN topic_sources ts ON ts.source_id = s.id
    WHERE s.platform = $1 AND s.is_active = TRUE AND ts.topic_id = $2
"""

# ---------------------------------------------------------------------------
# Global adapter registry (populated at worker startup)
# ---------------------------------------------------------------------------

_ADAPTERS: dict = {}  # adapter_id → SourceAdapterBase instance
_CIRCUIT_BREAKERS: dict[str, AdapterCircuitBreaker] = {}  # adapter_id → breaker


# ---------------------------------------------------------------------------
# Credential validation — checked at startup before instantiation
# ---------------------------------------------------------------------------

_REQUIRED_CREDENTIALS: dict[str, list[tuple[str, str]]] = {
    "bluesky": [
        ("bluesky_handle", "BLUESKY_HANDLE"),
        ("bluesky_password", "BLUESKY_PASSWORD"),
    ],
    "reddit": [
        ("reddit_client_id", "REDDIT_CLIENT_ID"),
        ("reddit_client_secret", "REDDIT_CLIENT_SECRET"),
    ],
    "telegram": [
        ("telegram_api_id", "TELEGRAM_API_ID"),
        ("telegram_api_hash", "TELEGRAM_API_HASH"),
        ("telegram_session_string", "TELEGRAM_SESSION_STRING"),
    ],
    "x": [
        ("x_bearer_token", "X_BEARER_TOKEN"),
    ],
    "instagram": [
        ("instagram_username", "INSTAGRAM_USERNAME"),
        ("instagram_password", "INSTAGRAM_PASSWORD"),
    ],
    "youtube": [
        ("youtube_api_key", "YOUTUBE_API_KEY"),
    ],
    "whatsapp": [],  # QR-based auth via bridge — no env var credentials
}


def _validate_adapter_credentials(adapter_name: str, s) -> list[str]:
    """Return list of missing credential env var names for the adapter.

    Empty list means all required credentials are present.
    """
    required = _REQUIRED_CREDENTIALS.get(adapter_name, [])
    missing = []
    for attr, env_name in required:
        val = getattr(s, attr, None)
        if val is None:
            missing.append(env_name)
    return missing


# ---------------------------------------------------------------------------
# ARQ startup / shutdown hooks
# ---------------------------------------------------------------------------


async def startup(ctx: dict) -> None:
    """Initialise DB pool, ARQ pool, and authenticate all enabled adapters."""
    from anveshak.db import create_db_pool

    ctx["db_pool"] = await create_db_pool(settings.postgres_url)
    ctx["arq_pool"] = ctx["redis"]  # ARQ passes redis connection in ctx["redis"]
    # The counters below live in this process, so this process serves them.
    # The scheduler's /metrics is a different process and never sees them (#70).
    start_http_server(settings.metrics_port, registry=METRICS_REGISTRY)
    log.info("social_worker.metrics_server_started", port=settings.metrics_port)
    # 8A.19 - expired and failed jobs counted and logged (#70)
    observe_arq_outcomes(
        WorkerSettings.queue_name,
        expired_counter=arq_jobs_expired_total,
        failed_counter=arq_jobs_failed_total,
    )

    # Import adapters here to avoid circular imports
    from .adapters.bluesky import BlueskyAdapter
    from .adapters.instagram import (
        INSTAGRAM_CIRCUIT_BREAKER_COOLDOWN_S,
        INSTAGRAM_CIRCUIT_BREAKER_THRESHOLD,
        InstagramAdapter,
        InstagramRateLimitGuard,
    )
    from .adapters.reddit import RedditAdapter
    from .adapters.telegram import TelegramAdapter
    from .adapters.whatsapp import WhatsAppAdapter
    from .adapters.x_adapter import make_x_adapter
    from .adapters.youtube_adapter import YouTubeAdapter, YouTubeQuotaGuard

    candidates: list = []

    # Validate credentials before instantiation — clear warnings, no crash
    adapter_configs = [
        (settings.reddit_adapter_enabled, "reddit", lambda: RedditAdapter()),
        (
            settings.bluesky_adapter_enabled,
            "bluesky",
            lambda: BlueskyAdapter(
                quota_guard=__import__(
                    "anveshak.social.adapters.bluesky", fromlist=["BlueskyQuotaGuard"]
                ).BlueskyQuotaGuard(ctx["arq_pool"], settings.bluesky_daily_call_cap)
            ),
        ),
        (settings.telegram_adapter_enabled, "telegram", lambda: TelegramAdapter()),
        (settings.x_adapter_enabled, "x", lambda: make_x_adapter(ctx["arq_pool"])),
        (
            settings.instagram_adapter_enabled,
            "instagram",
            lambda: InstagramAdapter(
                rate_guard=InstagramRateLimitGuard(
                    ctx["arq_pool"], settings.instagram_hourly_call_cap
                )
            ),
        ),
        (
            settings.youtube_adapter_enabled,
            "youtube",
            lambda: YouTubeAdapter(
                quota_guard=YouTubeQuotaGuard(ctx["arq_pool"], settings.youtube_daily_quota_cap)
            ),
        ),
        (
            settings.whatsapp_adapter_enabled,
            "whatsapp",
            lambda: WhatsAppAdapter(redis=ctx["arq_pool"]),
        ),
    ]

    for enabled, name, factory in adapter_configs:
        if not enabled:
            continue
        missing = _validate_adapter_credentials(name, settings)
        if missing:
            log.warning(
                "social.adapter_missing_credentials",
                adapter=name,
                missing=missing,
                hint=f"Set {', '.join(missing)} to enable {name} adapter",
            )
            continue
        candidates.append(factory())

    for adapter in candidates:
        try:
            await adapter.authenticate()
            _ADAPTERS[adapter.adapter_id] = adapter
            # Instagram uses higher threshold + longer cooldown (Meta bans are 24h)
            if adapter.platform == "instagram":
                cb_threshold = INSTAGRAM_CIRCUIT_BREAKER_THRESHOLD
                cb_cooldown = INSTAGRAM_CIRCUIT_BREAKER_COOLDOWN_S
            else:
                cb_threshold = settings.social_circuit_breaker_threshold
                cb_cooldown = settings.social_circuit_breaker_cooldown_s
            _CIRCUIT_BREAKERS[adapter.adapter_id] = AdapterCircuitBreaker(
                ctx["arq_pool"],
                adapter.adapter_id,
                threshold=cb_threshold,
                cooldown_s=cb_cooldown,
            )
            log.info("social.adapter_ready", adapter_id=adapter.adapter_id)
        except AdapterAuthError as exc:
            log.error(
                "social.adapter_auth_failed",
                adapter_id=adapter.adapter_id,
                error=str(exc),
            )
            # Do NOT crash — other adapters may still work (criteria 3.5)

    log.info("social.worker_ready", adapters=list(_ADAPTERS.keys()))


async def shutdown(ctx: dict) -> None:
    await ctx["db_pool"].close()


# ---------------------------------------------------------------------------
# Adapter logout signal — alerts analysts via WebSocket
# ---------------------------------------------------------------------------

SQL_INSERT_ADAPTER_ALERT_SIGNAL = """
    INSERT INTO signals (
        id, topic_id, cluster_id, signal_type, description, evidence,
        status, created_at, updated_at, labels
    ) VALUES ($1, $2, NULL, 'adapter_logout', $3, $4::jsonb, 'new', $5, $5,
              '{"classification":"SYSTEM_ALERT","domain":"social","owner_org":"anveshak"}'::jsonb)
    ON CONFLICT (id) DO NOTHING
"""


async def _fire_adapter_logout_signal(
    pool: asyncpg.Pool,
    adapter_id: str,
    platform: str,
    topic_id: str,
    reason: str,
) -> None:
    """Insert a signal so analysts see the logout in their topic dashboard."""
    signal_id = str(uuid.uuid4())
    now = datetime.now(UTC)
    description = f"{platform.title()} adapter logged out — re-scan QR to resume monitoring"
    evidence = {
        "adapter_id": adapter_id,
        "platform": platform,
        "reason": reason,
    }
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                SQL_INSERT_ADAPTER_ALERT_SIGNAL,
                signal_id,
                topic_id,
                description,
                evidence,
                now,
            )
        log.warning("social.adapter_logout_signal_fired", topic_id=topic_id, adapter_id=adapter_id)
    except Exception as exc:
        log.error("social.adapter_logout_signal_failed", error=str(exc))


# ---------------------------------------------------------------------------
# Source health from collection
# ---------------------------------------------------------------------------


async def _record_contacted_sources(
    pool: asyncpg.Pool, source_ids: set[str], *, adapter_id: str
) -> None:
    """Record every source this cycle reached as healthy, once each.

    An item from a source is the only per-source evidence an adapter gives:
    adapters log and skip a channel they cannot read rather than raise, and a
    channel can be quiet or filtered by keyword with nothing wrong. So a
    source that yielded nothing keeps the health it had, and an adapter
    failure (auth, rate limit) is the adapter's circuit breaker's business,
    never a source's health.

    Never raises: health is enrichment, and the items are already stored.
    """
    if not source_ids:
        return
    failed: list[str] = []
    try:
        async with pool.acquire() as conn:
            for source_id in sorted(source_ids):
                try:
                    transition = await record_outcome(conn, source_id, HealthOutcome.healthy())
                    if transition is not None and transition.recovered:
                        log.info(
                            "social.source_recovered", adapter_id=adapter_id, source_id=source_id
                        )
                except Exception as exc:
                    failed.append(source_id)
                    log.warning(
                        "social.health_record_failed",
                        adapter_id=adapter_id,
                        source_id=source_id,
                        error=str(exc),
                        reason="health is left as it was; the collected items stand",
                    )
    except Exception as exc:
        log.warning(
            "social.health_record_failed",
            adapter_id=adapter_id,
            sources=len(source_ids),
            error=str(exc),
            reason="no connection; health is left as it was, the collected items stand",
        )
        return
    log.info(
        "social.health_recorded",
        adapter_id=adapter_id,
        sources=len(source_ids) - len(failed),
        failed=len(failed),
    )


# ---------------------------------------------------------------------------
# ARQ job: poll_social_topic
# ---------------------------------------------------------------------------


async def poll_social_topic(ctx: dict, topic_id: str, include_x: bool = True) -> dict:
    """Poll all enabled adapters for a single topic.

    Enqueued once per topic per poll cycle by main.py.
    include_x: when False, X adapter is skipped this cycle (x_poll_interval_s not yet elapsed,
               criteria 3.25 — X respects its own independent polling interval).
    Returns summary of inserted counts per platform.
    """
    db_pool: asyncpg.Pool = ctx["db_pool"]
    arq_pool: ArqRedis = ctx["arq_pool"]

    async with db_pool.acquire() as conn:
        topic_row = await conn.fetchrow(
            "SELECT id, keywords, org_id FROM topics WHERE id = $1 AND status = 'active'",
            topic_id,
        )
    if not topic_row:
        log.warning("social.poll.topic_not_found", topic_id=topic_id)
        return {"inserted": 0}

    keywords: list[str] = list(topic_row["keywords"] or [])
    topic_org_id: str | None = topic_row.get("org_id")
    summary: dict[str, int] = {}

    for adapter_id, adapter in _ADAPTERS.items():
        platform = adapter.platform

        # Circuit breaker — skip adapters that are in OPEN state
        cb = _CIRCUIT_BREAKERS.get(adapter_id)
        if cb and not await cb.allows_call():
            log.info("social.circuit_breaker.skipped", adapter_id=adapter_id)
            continue

        # Respect X-specific poll interval — skip if not yet due (criteria 3.25)
        if platform == "twitter" and not include_x:
            log.debug(
                "social.x_poll_skipped",
                adapter_id=adapter_id,
                reason="x_poll_interval_s not elapsed",
            )
            continue

        async with db_pool.acquire() as conn:
            source_rows = await conn.fetch(SQL_GET_SOURCES_FOR_PLATFORM, platform, topic_id)
        source_handles = [r["url_or_handle"] for r in source_rows]

        inserted = 0
        contacted: set[str] = set()
        import time as _time

        _poll_t0 = _time.monotonic()
        try:
            social_api_calls_total.labels(platform=platform).inc()
            async for raw_item in adapter.collect(keywords, source_handles, topic_id):
                try:
                    new = await ingest_raw_item(
                        raw_item,
                        topic_id,
                        db_pool,
                        arq_pool,
                        adapter_id,
                        org_id=topic_org_id,
                        # Only a search adapter may register the account a
                        # post came from as a source (ADR 0014).
                        registers_sources=adapter.registers_sources,
                        contacted_sources=contacted,
                    )
                    if new:
                        inserted += 1
                except Exception as exc:
                    log.warning(
                        "social.ingest_error",
                        adapter_id=adapter_id,
                        url=raw_item.url,
                        error=str(exc),
                    )

        except AdapterAuthError as exc:
            log.warning("social.auth_error_during_collect", adapter_id=adapter_id, error=str(exc))
            refreshed = await adapter.refresh_credentials()
            if refreshed:
                log.info("social.credentials_refreshed", adapter_id=adapter_id)
            else:
                if cb:
                    await cb.record_failure()
                # Fire logout signal for WhatsApp (QR-based auth cannot be refreshed)
                if "logged out" in str(exc).lower():
                    await _fire_adapter_logout_signal(
                        pool=db_pool,
                        adapter_id=adapter_id,
                        platform=platform,
                        topic_id=topic_id,
                        reason=str(exc),
                    )
        except AdapterRateLimitError as exc:
            log.warning("social.rate_limited", adapter_id=adapter_id, error=str(exc))
            social_rate_limit_total.labels(platform=platform).inc()
            if cb:
                await cb.record_failure()
        except AdapterDegradedError as exc:
            log.warning("social.degraded", adapter_id=adapter_id, error=str(exc))
            if cb:
                await cb.record_failure()
        except Exception as exc:
            log.error("social.adapter_error", adapter_id=adapter_id, error=str(exc))
            if cb:
                await cb.record_failure()
        else:
            if cb:
                await cb.record_success()

        social_poll_duration_seconds.labels(platform=platform).observe(_time.monotonic() - _poll_t0)
        # After the adapter's own outcome, whatever it was: a source that gave
        # items before a later failure was still reached.
        await _record_contacted_sources(db_pool, contacted, adapter_id=adapter_id)
        summary[platform] = inserted
        log.info(
            "social.poll.done",
            topic_id=topic_id,
            adapter_id=adapter_id,
            inserted=inserted,
        )

    return {"topic_id": topic_id, "inserted_by_platform": summary}


# ---------------------------------------------------------------------------
# ARQ job: fetch_source_metadata — on-demand profile metadata for assessments
# ---------------------------------------------------------------------------


async def fetch_source_metadata(
    ctx: dict,
    platform: str,
    handle: str,
    assessment_id: str,
) -> dict | None:
    """Fetch platform profile metadata and store in source_assessments.platform_metadata.

    Called from API service when creating a source assessment.
    Looks up the adapter by platform, calls fetch_profile_metadata(handle),
    then UPDATEs the assessment row with the result.
    """
    # Find adapter for this platform
    adapter = None
    for a in _ADAPTERS.values():
        if a.platform == platform:
            adapter = a
            break

    if adapter is None:
        log.info(
            "social.fetch_metadata.no_adapter",
            platform=platform,
            reason="adapter not enabled or not authenticated",
        )
        return None

    metadata = await adapter.fetch_profile_metadata(handle)
    if metadata is None:
        log.info("social.fetch_metadata.empty", platform=platform, handle=handle)
        return None

    # Store in assessment row. Every adapter returns JSON-safe values
    # (dates already ISO strings), and the jsonb codec serialises the dict once
    # (ADR 0012).
    pool = ctx.get("db_pool")
    if pool:
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE source_assessments SET platform_metadata = $1, updated_at = NOW() WHERE id = $2",
                metadata,
                assessment_id,
            )
        log.info(
            "social.fetch_metadata.stored",
            platform=platform,
            handle=handle,
            assessment_id=assessment_id,
        )

    return metadata


# ---------------------------------------------------------------------------
# ARQ WorkerSettings
# ---------------------------------------------------------------------------


class WorkerSettings:
    queue_name = "arq:social"  # Isolated queue — avoids cross-worker job theft
    functions = [poll_social_topic, fetch_source_metadata]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(settings.redis_url)
    max_jobs = 10
    job_timeout = 300
    # ARQ's default is 3600s, so a wedged worker stays "healthy" for an hour.
    # The container healthcheck reads this key's presence, so the interval is
    # also the detection window for a frozen event loop.
    health_check_interval = 30
