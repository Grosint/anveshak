"""Situation Phase, Warning Time and Observed For - issue #64. See ADR 0008.

Derived on every read from a Situation's dated timeline and the days its
member content was published, never stored. Every date here is a Publication
Time, on a UTC day: a signal's date is the latest Publication Time among its
evidence, and is never the time a detection pass ran, which is what once read
as a September resurgence of an arc that ended in July.

The phases, in the order they are decided:

- mobilising: a mobilisation call whose stated date is still ahead of
  Reference Time, or which was published inside the quiet window. A stated
  date still to come outranks silence, because it is what an analyst most
  needs to see.
- quiet: no signal and no member content published inside the quiet window.
- resurgent: convergence published inside the quiet window, in a run of
  activity that broke a silence longer than the resurgent window. The
  silence must be the one directly before the current run, and the run must
  have begun inside the resurgent window: a story that came back months ago
  and has been steady since is forming again, not resurgent for good.
- forming: everything else that is active. Convergence without a call, and
  also activity whose last call stated a date that has passed, since the
  four phases are the whole vocabulary.

There is deliberately no event phase: Anveshak observes that a date was
stated, never that an event occurred.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import structlog
from anveshak.models import SignalType, SituationPhase, SituationWarning

log = structlog.get_logger(__name__)

MOBILIZATION_CALL = SignalType.MOBILIZATION_CALL.value

# The signals that report independent sources converging on one story. A
# resurgence is new convergence; a single new item is not. Only
# threshold_crossed is a SignalType member: the other two are written by
# analyst/signal_engine.py and analyst/identifier_signals.py as plain strings.
CONVERGENCE_SIGNAL_TYPES = frozenset(
    {"multi_source_convergence", "threshold_crossed", "identifier_convergence"}
)


@dataclass(frozen=True)
class DatedSignal:
    """One timeline entry, as the phase and Warning Time read it."""

    signal_type: str
    published_at: datetime
    earliest_published_at: datetime
    stated_date: date | None

    @property
    def day(self) -> date:
        return _utc_day(self.published_at)


def _utc_day(moment: datetime) -> date:
    return moment.astimezone(UTC).date()


def _stated_date(row: dict[str, Any]) -> date | None:
    """The date a mobilisation call stated, or None when it named none.

    The analyst writes an ISO date or null. Anything else is logged and read
    as no date, since a wrong Warning Time is worse than none.
    """
    raw = row.get("stated_date")
    if row["signal_type"] != MOBILIZATION_CALL or not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        log.warning(
            "situations.phase.unreadable_stated_date",
            signal_id=row.get("signal_id"),
            situation_id=row.get("situation_id"),
        )
        return None


def dated_signals(timeline_rows: Iterable[dict[str, Any]]) -> list[DatedSignal]:
    """The timeline rows that carry a Publication Time, oldest first.

    A signal with no dated evidence is left out, as it is from the timeline.
    """
    signals = [
        DatedSignal(
            signal_type=row["signal_type"],
            published_at=row["published_at"],
            earliest_published_at=row["earliest_published_at"],
            stated_date=_stated_date(row),
        )
        for row in timeline_rows
        if row["published_at"] is not None
    ]
    return sorted(signals, key=lambda s: s.published_at)


def situation_phase(
    signals: Sequence[DatedSignal],
    content_days: Iterable[date],
    *,
    reference_time: datetime,
    quiet_window_days: int,
    resurgent_window_days: int,
) -> SituationPhase:
    """Where the Situation stands at reference_time. See the module docstring."""
    today = _utc_day(reference_time)
    recent_from = today - timedelta(days=quiet_window_days)

    for call in (s for s in signals if s.signal_type == MOBILIZATION_CALL):
        if call.stated_date is not None and call.stated_date >= today:
            return SituationPhase.MOBILISING
        if recent_from <= call.day <= today:
            return SituationPhase.MOBILISING

    activity = sorted(
        {d for d in content_days if d <= today} | {s.day for s in signals if s.day <= today}
    )
    if not activity or activity[-1] < recent_from:
        return SituationPhase.QUIET

    recent_convergence = any(
        s.signal_type in CONVERGENCE_SIGNAL_TYPES and recent_from <= s.day <= today for s in signals
    )
    if recent_convergence:
        silence = timedelta(days=resurgent_window_days)
        quiet = timedelta(days=quiet_window_days)
        # The current run: back from the latest activity, for as long as no
        # gap inside it is long enough to have made the Situation quiet.
        start = len(activity) - 1
        while start > 0 and activity[start] - activity[start - 1] <= quiet:
            start -= 1
        if (
            start > 0
            and activity[start] - activity[start - 1] > silence
            and activity[start] >= today - silence
        ):
            return SituationPhase.RESURGENT

    return SituationPhase.FORMING


def situation_warning(signals: Sequence[DatedSignal]) -> SituationWarning | None:
    """Warning Time and Observed For against the latest future date stated.

    The latest stated date is the one still to watch for. Its Warning Time
    runs from the earliest Publication Time of any item stating it, across
    every call that names it. A date that had already passed when it was
    first published was not a future date, so it gives no Warning Time.

    The items stating a date are the call's evidence: the items its phrase
    matched. The date itself is extracted from one of them, so this assumes
    the items one call matched state the same date, which is what a call is.
    None when no call states a future date: no field, rather than a zero.
    """
    first_stated: dict[date, datetime] = {}
    for call in signals:
        if call.stated_date is None:
            continue
        seen = first_stated.get(call.stated_date)
        if seen is None or call.earliest_published_at < seen:
            first_stated[call.stated_date] = call.earliest_published_at

    future = {d: at for d, at in first_stated.items() if d >= _utc_day(at)}
    if not future:
        return None

    stated = max(future)
    first_stated_at = future[stated]
    earliest_signal = min(s.day for s in signals)
    observed_for = (stated - earliest_signal).days
    if observed_for < 0:
        log.info(
            "situations.warning.detected_after_stated_date",
            stated_date=stated.isoformat(),
            lag_days=-observed_for,
        )
    return SituationWarning(
        stated_date=stated,
        first_stated_at=first_stated_at,
        warning_time_days=(stated - _utc_day(first_stated_at)).days,
        observed_for_days=observed_for if observed_for >= 0 else None,
    )
