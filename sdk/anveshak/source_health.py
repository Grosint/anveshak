"""Source health: the one copy of the transition rules.

Health is the result of the latest contact with a source, whether that contact
was a scrape or a probe. Every writer of ``sources.health_status`` goes through
record_outcome, so the rules below exist once:

- a healthy contact gives ``healthy`` and resets the failure count to 0;
- a soft failure (a paywall heuristic, a short page) gives ``degraded`` and
  keeps the failure count, so it can never escalate to ``down``;
- a hard failure (no connection, an HTTP error, no content) increments the
  count, and SOURCE_HEALTH_DOWN_AFTER_FAILURES or more gives ``down``.

``unverified`` is the state of a source nothing has reached yet. No outcome
writes it.

The new count and status are computed inside one UPDATE from the row's own
values, never read into Python and written back, so a scrape and a probe that
finish at the same time cannot lose a failure. See docs/source_health_plan.md.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal, Optional

from anveshak.db import DBConnection

from .source_health_settings import SourceHealthSettings

HealthStatus = Literal["unverified", "healthy", "degraded", "down"]

# health_error is shown to an analyst on the Source Manager, so it is a short
# reason rather than a traceback.
MAX_HEALTH_ERROR_CHARS = 200

_settings = SourceHealthSettings()

# health_error is read by every analyst of every org that sees the source, and
# its text comes from fetch errors and exceptions, which can quote a URL.
_URL_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@]+@")
_URL_QUERY = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://[^\s?#]*)[?#]\S*")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")


def clean_health_error(error: str) -> str:
    """The reason as an analyst may read it.

    Credentials in a URL (a proxy's ``socks5://user:pass@``, a source URL
    with a password) and query strings, which can carry keys, are removed;
    control characters become spaces; the text is bounded.
    """
    text = _URL_USERINFO.sub(r"\1", error)
    text = _URL_QUERY.sub(r"\1", text)
    text = _CONTROL.sub(" ", text).strip()
    return text[:MAX_HEALTH_ERROR_CHARS]


@dataclass(frozen=True)
class HealthOutcome:
    """What one contact with a source found.

    Build one with healthy(), hard() or soft() rather than by hand, so a
    failure always carries the reason an analyst reads.
    """

    status: Literal["healthy", "degraded"]
    error: Optional[str] = None
    hard_failure: bool = False

    def __post_init__(self) -> None:
        if self.status == "healthy" and (self.error is not None or self.hard_failure):
            raise ValueError("a healthy outcome carries no error and is no failure")
        if self.status == "degraded" and not self.error:
            raise ValueError("a failed outcome must say why it failed")

    @classmethod
    def healthy(cls) -> HealthOutcome:
        return cls("healthy")

    @classmethod
    def hard(cls, error: str) -> HealthOutcome:
        """The source could not be read: counts toward ``down``."""
        return cls("degraded", clean_health_error(error) or "unknown error", hard_failure=True)

    @classmethod
    def soft(cls, error: str) -> HealthOutcome:
        """The source answered, with something we would not store."""
        return cls("degraded", clean_health_error(error) or "unknown error", hard_failure=False)


@dataclass(frozen=True)
class HealthTransition:
    """The row's health before and after one recorded outcome."""

    previous: HealthStatus
    current: HealthStatus
    consecutive_failures: int

    @property
    def tripped(self) -> bool:
        """The source has just gone down, and scrapes now leave it out."""
        return self.current == "down" and self.previous != "down"

    @property
    def recovered(self) -> bool:
        """A down source was reached again."""
        return self.previous == "down" and self.current == "healthy"


# prev locks the row and reads it as it is after any writer that held the lock
# first, so the new values are computed from the latest row, never from a
# copy read earlier. A hard failure is counted only when the last contact is
# older than the failure window ($6 seconds): a source linked to several
# topics is reached once per topic job, and one outage in one poll cycle must
# count once, not once per topic. $2 status, $3 error, $4 whether a hard
# failure may be counted, $5 the down threshold, $7 whether this is a hard
# failure at all. The status follows $7, not $4: a failure that is not counted
# still leaves a down source down.
SQL_RECORD_OUTCOME = """
    WITH prev AS (
        SELECT id, health_status, consecutive_failures,
               $4::boolean AND (
                   last_checked_at IS NULL
                   OR last_checked_at <= NOW() - make_interval(secs => $6::int)
               ) AS counted
        FROM sources WHERE id = $1 FOR UPDATE
    ),
    next AS (
        SELECT id, health_status AS previous_status,
               CASE
                   WHEN $2::text = 'healthy' THEN 0
                   WHEN counted THEN consecutive_failures + 1
                   ELSE consecutive_failures
               END AS failures
        FROM prev
    )
    UPDATE sources s
    SET consecutive_failures = next.failures,
        health_status = CASE
            WHEN $2::text = 'healthy' THEN 'healthy'
            WHEN $7::boolean AND next.failures >= $5::int THEN 'down'
            ELSE 'degraded'
        END,
        health_error = $3::text,
        last_checked_at = NOW(),
        updated_at = NOW()
    FROM next
    WHERE s.id = next.id
    RETURNING next.previous_status AS previous_status,
              s.health_status AS health_status,
              s.consecutive_failures AS consecutive_failures
"""


async def record_outcome(
    conn: DBConnection,
    source_id: str,
    outcome: HealthOutcome,
    *,
    may_go_down: bool = True,
) -> Optional[HealthTransition]:
    """Write one outcome to the source's row. None when the source is gone.

    may_go_down=False records a hard failure without counting it, so it can
    never take the source down. For an on-demand probe an analyst triggers:
    sources are shared across orgs and scrapes skip a down source, so one
    org's repeated re-checks during an outage must not stop collection for
    every org. Down is decided by scheduled contact only.
    """
    row = await conn.fetchrow(
        SQL_RECORD_OUTCOME,
        source_id,
        outcome.status,
        outcome.error,
        outcome.hard_failure and may_go_down,
        _settings.source_health_down_after_failures,
        _settings.source_health_failure_window_s,
        outcome.hard_failure,
    )
    if row is None:
        return None
    return HealthTransition(
        previous=row["previous_status"],
        current=row["health_status"],
        consecutive_failures=row["consecutive_failures"],
    )
