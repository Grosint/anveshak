"""X/Twitter adapter — M3 (criteria 3.20–3.26).

SPEND GUARD IS CRITICAL.
X API charges $0.005 per post read and $0.010 per user read. The cap is in
post-read units, and each call is charged for its posts and their authors.
XSpendGuard atomically enforces the monthly cap
using a Redis counter keyed by calendar month. It hard-stops ALL X API calls
when the cap is reached — never exceeded silently (criteria 3.22, 3.30).

Monthly reset is automatic: the counter key includes {YYYY-MM}, so a new
month produces a fresh key with a TTL set to the seconds remaining in the month
(criteria 3.24).

XPollingAdapter:  default mode — tweepy recent search, 15-min intervals
XStreamAdapter:   raises NotImplementedError (Enterprise API required, criteria 3.26)
make_x_adapter(): factory that returns the correct class by settings.x_adapter_mode
"""

from __future__ import annotations

import re
import unicodedata
from datetime import UTC, datetime
from typing import AsyncIterator

import structlog
import tweepy
import tweepy.asynchronous
from arq import ArqRedis

from ..settings import settings
from .base import (
    AdapterAuthError,
    AdapterRateLimitError,
    RawItem,
    SourceAdapterBase,
)

log = structlog.get_logger(__name__)

# ---------------------------------------------------------------------------
# Spend Guard — Redis atomic counter (criteria 3.22–3.24)
# ---------------------------------------------------------------------------


def _monthly_key() -> str:
    """Redis key for the current month's X read counter."""
    return f"anveshak:x:monthly_reads:{datetime.now(UTC).strftime('%Y-%m')}"


def _seconds_until_month_end() -> int:
    """Seconds from now until midnight on the 1st of next month (UTC)."""
    now = datetime.now(UTC)
    # First second of next month
    if now.month == 12:
        next_month_start = datetime(now.year + 1, 1, 1, tzinfo=UTC)
    else:
        next_month_start = datetime(now.year, now.month + 1, 1, tzinfo=UTC)
    return max(1, int((next_month_start - now).total_seconds()))


class XSpendGuard:
    """Atomic spend guard backed by Redis Lua script.

    check_and_increment(units=N) must be called BEFORE every X API call.
    Returns True  → under cap, call is permitted, counter incremented by N.
    Returns False → the call would cross the cap, so it is BLOCKED entirely.

    X charges per item retrieved, not per call, so ``units`` is the number of
    items the call asks for. Incrementing by one per call would make the cap
    meaningless the moment max_results moved off 1.

    Uses a Lua script for true atomicity — no race window between
    INCRBY and cap check that could allow concurrent calls to overshoot.
    """

    # Lua script: atomically check cap, increment by units, set TTL on first
    # use. Returns the new count on success, -1 when the call would cross the
    # cap. A partial charge is never left behind: the whole increment is
    # rolled back rather than the call being allowed to run half-paid.
    _LUA_CHECK_AND_INCREMENT = """\
local key = KEYS[1]
local cap = tonumber(ARGV[1])
local ttl = tonumber(ARGV[2])
local units = tonumber(ARGV[3])
local current = tonumber(redis.call('GET', key) or '0')
if current + units > cap then
    return -1
end
local new_count = redis.call('INCRBY', key, units)
if new_count == units then
    redis.call('EXPIRE', key, ttl)
end
if new_count > cap then
    redis.call('DECRBY', key, units)
    return -1
end
return new_count
"""

    def __init__(self, redis: ArqRedis, cap: int) -> None:
        self._redis = redis
        self._cap = cap

    async def check_and_increment(self, units: int = 1) -> bool:
        """Atomically charge ``units`` reads against the monthly cap.

        The entire check-increment-TTL sequence runs as a single atomic
        Redis operation. Concurrent calls cannot race past the cap.
        """
        key = _monthly_key()
        ttl = _seconds_until_month_end()
        units = max(1, int(units))

        # redis-py declares keys_and_args as str, and the Lua calls tonumber()
        # on every ARGV, so pass strings rather than relying on client encoding.
        # redis-py types eval() against the sync client, which declares a str
        # return. ArqRedis is async and awaits fine at runtime.
        result = int(
            await self._redis.eval(  # pyright: ignore[reportGeneralTypeIssues]
                self._LUA_CHECK_AND_INCREMENT, 1, key, str(self._cap), str(ttl), str(units)
            )
        )

        if result == -1:
            log.warning(
                "x.spend_guard.cap_reached",
                cap=self._cap,
                units_requested=units,
                key=key,
            )
            return False

        if result == units:
            log.info("x.spend_guard.month_started", cap=self._cap, ttl_seconds=ttl)

        log.debug("x.spend_guard.ok", monthly_reads=result, cap=self._cap)
        return True

    async def current_count(self) -> int:
        """Read current monthly count without incrementing (for health checks)."""
        val = await self._redis.get(_monthly_key())
        return int(val) if val else 0


# ---------------------------------------------------------------------------
# X Polling Adapter (criteria 3.20–3.25)
# ---------------------------------------------------------------------------


# X usernames are letters, digits and underscores; X documents 15 at most.
# The character set is what keeps a username from spoofing another name, so
# the length bound is loose: an account past the documented limit keeps its
# name rather than falling back to its id.
_USERNAME = re.compile(r"[A-Za-z0-9_]{1,50}")


def _author_url(author_id: str) -> str:
    """The account link for an X user, by the id that survives a rename."""
    return f"https://x.com/i/user/{author_id}"


# Longest display name kept in a source name. X caps display names at 50
# characters, so this only bites on a value that is not what X documents.
_MAX_DISPLAY_NAME_CHARS = 100


def _clean_display_name(value: object) -> str:
    """The account's own display name, safe to show in a source list.

    The account owner controls it. Control and format characters, which
    include the bidirectional overrides and zero-width characters that make
    one name render as another, are removed, and the length is capped.
    """
    if not isinstance(value, str):
        return ""
    kept = "".join(ch for ch in value if unicodedata.category(ch) not in ("Cc", "Cf"))
    return " ".join(kept.split())[:_MAX_DISPLAY_NAME_CHARS]


def _valid_username(user: object | None) -> str | None:
    """The account's username, or None when it is absent or not one X would issue."""
    username = getattr(user, "username", None) if user is not None else None
    if isinstance(username, str) and _USERNAME.fullmatch(username):
        return username
    return None


def _author_name(author_id: str, user: object | None) -> str:
    """Source name an analyst reads: "@username", with the display name if different.

    The username is the trusted part: X restricts it to letters, digits and
    underscore. The display name is shown after it, in brackets, never alone.
    """
    username = _valid_username(user)
    if username is None:
        return f"X user {author_id}"
    display = _clean_display_name(getattr(user, "name", None))
    if display and display != username:
        return f"@{username} ({display})"
    return f"@{username}"


class XPollingAdapter(SourceAdapterBase):
    """Polls Twitter/X recent search API.

    Pay-per-use. spend_guard is called before every API request.
    source_handles are ignored (X recent search is keyword-based, not account-based).
    Each tweet's source is the account that posted it, which ingest registers
    on first sight (registers_sources, ADR 0014).
    """

    adapter_id = "x-polling-v1"
    platform = "twitter"
    adapter_version = "1.0.0"
    registers_sources = True

    def __init__(self, redis: ArqRedis) -> None:
        self._client: tweepy.asynchronous.AsyncClient | None = None
        self._spend_guard: XSpendGuard | None = None
        self._redis = redis

    # ------------------------------------------------------------------
    # SourceAdapterBase implementation
    # ------------------------------------------------------------------

    async def authenticate(self) -> None:
        """Initialise tweepy AsyncClient from bearer token (criteria 3.20)."""
        if not settings.x_adapter_enabled:
            log.warning(
                "social.adapter_disabled",
                adapter=self.adapter_id,
                hint="Set X_ADAPTER_ENABLED=true to activate",
            )
            return
        if not settings.x_bearer_token:
            raise AdapterAuthError("X adapter enabled but X_BEARER_TOKEN not set")
        if settings.x_adapter_mode != "polling":
            raise ValueError(f"XPollingAdapter called with mode={settings.x_adapter_mode}")
        self._client = tweepy.asynchronous.AsyncClient(
            bearer_token=settings.x_bearer_token,
            wait_on_rate_limit=False,  # we manage rate limit ourselves
        )
        self._spend_guard = XSpendGuard(self._redis, settings.x_monthly_read_cap)
        log.info("x.authenticated", mode="polling", cap=settings.x_monthly_read_cap)

    async def collect(
        self,
        topic_keywords: list[str],
        source_handles: list[str],
        topic_id: str,
    ) -> AsyncIterator[RawItem]:
        """Search recent tweets for topic keywords (criteria 3.21)."""
        if self._client is None or self._spend_guard is None:
            log.warning("x.adapter.not_authenticated")
            return

        query = " OR ".join(f'"{kw}"' for kw in topic_keywords if kw)
        if not query:
            return

        # Language filter comes from settings. A hardcoded lang:en drops the
        # Hindi half of the discourse, and the seven-day search window makes
        # that loss permanent rather than recoverable by a later backfill.
        languages = [code for code in settings.x_search_languages if code]
        lang_filter = ""
        if languages:
            lang_clause = " OR ".join(f"lang:{code}" for code in languages)
            lang_filter = f" ({lang_clause})" if len(languages) > 1 else f" {lang_clause}"

        # SPEND GUARD — must check before every API call (criteria 3.22, 3.30)
        # Charged per item, so the guard is charged the width this call asks
        # for rather than one per call. Rule 11. The author of each tweet is
        # expanded in the same call and may be billed as a user read, so the
        # charge is the worst case of every tweet by a different author. It is
        # not refunded afterwards: the guard cannot see what X billed.
        units = settings.x_max_results * (1 + settings.x_user_read_units)
        allowed = await self._spend_guard.check_and_increment(units=units)
        if not allowed:
            return  # hard stop — no API call made (criteria 3.30)

        try:
            response = await self._client.search_recent_tweets(
                query=f"{query} -is:retweet{lang_filter}",
                max_results=settings.x_max_results,
                tweet_fields=["created_at", "lang", "author_id", "public_metrics"],
                expansions=["author_id"],
                user_fields=["username", "name"],
            )
        except tweepy.TooManyRequests as exc:
            raise AdapterRateLimitError("X API rate limit hit") from exc
        except tweepy.Unauthorized as exc:
            raise AdapterAuthError(f"X bearer token rejected: {exc}") from exc
        except tweepy.TweepyException as exc:
            log.warning("x.search_error", error=str(exc))
            return

        # tweepy types AsyncClient.search_recent_tweets as returning the union
        # ClientResponse | Response | dict; with the default return_type it is a
        # Response, which carries .data.
        if not response.data:  # pyright: ignore[reportAttributeAccessIssue]
            return

        includes = getattr(response, "includes", None) or {}
        users = {str(user.id): user for user in includes.get("users", None) or []}

        for tweet in response.data:  # pyright: ignore[reportAttributeAccessIssue]
            raw_author_id = getattr(tweet, "author_id", None)
            # X ids are numeric. Anything else cannot name an account, and
            # would put an arbitrary string into the source URL.
            if not raw_author_id or not str(raw_author_id).isdigit():
                # Without an author there is no source to attach the tweet to.
                log.warning("x.tweet.no_author", tweet_id=str(tweet.id))
                continue
            author_id = str(raw_author_id)
            user = users.get(author_id)
            if user is None:
                log.warning("x.author.not_expanded", tweet_id=str(tweet.id), author_id=author_id)

            # Capture engagement metrics from public_metrics
            engagement: dict[str, int | float] = {}
            metrics = getattr(tweet, "public_metrics", None) or {}
            for api_key, eng_key in (
                ("like_count", "likes"),
                ("retweet_count", "retweets"),
                ("reply_count", "replies"),
                ("quote_count", "quotes"),
                ("impression_count", "impressions"),
            ):
                val = metrics.get(api_key)
                if val is not None:
                    engagement[eng_key] = val

            yield RawItem(
                raw_text=tweet.text,
                url=f"https://x.com/i/web/status/{tweet.id}",
                platform=self.platform,
                captured_at=tweet.created_at or datetime.now(UTC),
                # created_at is requested in tweet_fields, so it is present
                # unless the platform omitted it. None stays None.
                published_at=tweet.created_at or None,
                # The source is the posting account, keyed by author id so it
                # survives a username change. The adapter id used to go here,
                # matched no sources row, and every tweet was dropped at ingest
                # after its reads were charged (ADR 0014).
                source_handle=_author_url(author_id),
                source_name=_author_name(author_id, user),
                language=tweet.lang if hasattr(tweet, "lang") else None,
                engagement=engagement or None,
                author_id=author_id,
                # Only a username X would issue is recorded as the handle.
                author_handle=_valid_username(user),
            )

    async def health(self) -> dict:
        now = datetime.now(UTC).isoformat()
        if self._client is None:
            return {"status": "DOWN", "checked_at": now}
        count = await self._spend_guard.current_count() if self._spend_guard else 0
        remaining = max(0, settings.x_monthly_read_cap - count)
        status = "HEALTHY" if remaining > 0 else "DEGRADED"
        return {
            "status": status,
            "checked_at": now,
            "monthly_reads_used": count,
            "monthly_reads_remaining": remaining,
            "cap": settings.x_monthly_read_cap,
        }


# ---------------------------------------------------------------------------
# X Stream Adapter — Enterprise API only (criteria 3.26)
# ---------------------------------------------------------------------------


class XStreamAdapter(SourceAdapterBase):
    """Real-time filtered stream — requires X Enterprise API contract."""

    adapter_id = "x-stream-v1"
    platform = "twitter"
    adapter_version = "1.0.0"

    async def authenticate(self) -> None:
        raise NotImplementedError(
            "X filtered stream requires Enterprise API access. "
            "Contact X Corp to negotiate a contract post-award. "
            "See hardware.md for upgrade path."
        )

    async def collect(self, topic_keywords, source_handles, topic_id):  # type: ignore[override]
        raise NotImplementedError("Enterprise API required")
        return  # unreachable — satisfies AsyncIterator typing
        yield

    async def health(self) -> dict:
        return {
            "status": "DOWN",
            "checked_at": datetime.now(UTC).isoformat(),
            "reason": "XStreamAdapter requires Enterprise API — not implemented",
        }


# ---------------------------------------------------------------------------
# Factory function
# ---------------------------------------------------------------------------


def make_x_adapter(redis: ArqRedis) -> SourceAdapterBase:
    """Return the correct X adapter based on settings.x_adapter_mode."""
    mode = settings.x_adapter_mode
    if mode == "polling":
        return XPollingAdapter(redis)
    if mode == "stream":
        return XStreamAdapter()
    raise ValueError(f"Unknown x_adapter_mode: {mode!r}. Expected 'polling' or 'stream'.")
