"""anveshak.source_health.record_outcome against the real schema.

The transition rules live in one UPDATE, so they are pinned here rather than in
a unit test: these were the rules of the three copies this module replaced
(scraper health._next_status, the api check-health route, create_source).
"""

from __future__ import annotations

import asyncio

import pytest
from anveshak.source_health import HealthOutcome, record_outcome

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_HARD = HealthOutcome.hard("connection refused")


@pytest.fixture(autouse=True)
def _count_every_failure(monkeypatch):
    """Back-to-back writes here stand for contacts in separate poll cycles.

    The failure window is pinned by its own tests below, which set it back.
    """
    from anveshak import source_health

    monkeypatch.setattr(source_health._settings, "source_health_failure_window_s", 0)


_SOFT = HealthOutcome.soft("Possible paywall")


async def _set(db_pool, source_id: str, status: str, failures: int) -> None:
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE sources SET health_status = $2, consecutive_failures = $3 WHERE id = $1",
            source_id,
            status,
            failures,
        )


async def _record(db_pool, source_id: str, outcome: HealthOutcome):
    async with db_pool.acquire() as conn:
        return await record_outcome(conn, source_id, outcome)


async def _row(db_pool, source_id: str):
    async with db_pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT health_status, consecutive_failures, health_error, last_checked_at "
            "FROM sources WHERE id = $1",
            source_id,
        )


async def test_healthy_resets_failures_and_clears_the_error(db_pool, make_source):
    source_id = await make_source()
    await _set(db_pool, source_id, "degraded", 2)

    transition = await _record(db_pool, source_id, HealthOutcome.healthy())

    row = await _row(db_pool, source_id)
    assert (row["health_status"], row["consecutive_failures"]) == ("healthy", 0)
    assert row["health_error"] is None
    assert row["last_checked_at"] is not None
    assert transition is not None
    assert (transition.previous, transition.current) == ("degraded", "healthy")


async def test_a_soft_failure_is_degraded_and_keeps_the_count(db_pool, make_source):
    source_id = await make_source()
    await _set(db_pool, source_id, "degraded", 2)

    await _record(db_pool, source_id, _SOFT)

    row = await _row(db_pool, source_id)
    assert (row["health_status"], row["consecutive_failures"]) == ("degraded", 2)
    assert row["health_error"] == "Possible paywall"


async def test_soft_failures_never_reach_down(db_pool, make_source):
    source_id = await make_source()
    for _ in range(10):
        await _record(db_pool, source_id, _SOFT)

    row = await _row(db_pool, source_id)
    assert (row["health_status"], row["consecutive_failures"]) == ("degraded", 0)


async def test_hard_failures_count_up_to_down(db_pool, make_source):
    source_id = await make_source()

    transitions = [await _record(db_pool, source_id, _HARD) for _ in range(3)]

    assert [(t.current, t.consecutive_failures) for t in transitions] == [
        ("degraded", 1),
        ("degraded", 2),
        ("down", 3),
    ]
    assert [t.tripped for t in transitions] == [False, False, True]


async def test_a_down_source_stays_down_and_does_not_trip_again(db_pool, make_source):
    source_id = await make_source()
    await _set(db_pool, source_id, "down", 10)

    transition = await _record(db_pool, source_id, _HARD)

    assert transition is not None
    assert (transition.current, transition.consecutive_failures) == ("down", 11)
    assert not transition.tripped


async def test_a_down_source_recovers_on_a_healthy_contact(db_pool, make_source):
    source_id = await make_source()
    await _set(db_pool, source_id, "down", 100)

    transition = await _record(db_pool, source_id, HealthOutcome.healthy())

    assert transition is not None
    assert transition.recovered
    assert transition.consecutive_failures == 0


async def test_the_down_threshold_is_the_setting(db_pool, make_source, monkeypatch):
    from anveshak import source_health

    monkeypatch.setattr(source_health._settings, "source_health_down_after_failures", 1)
    source_id = await make_source()

    transition = await _record(db_pool, source_id, _HARD)

    assert transition is not None
    assert transition.current == "down"


async def test_a_missing_source_records_nothing(db_pool):
    assert await _record(db_pool, "no-such-source", _HARD) is None


async def test_concurrent_failures_are_all_counted(db_pool, make_source):
    """A scrape and a probe finishing together must not lose a failure."""
    source_id = await make_source()

    async def _one() -> None:
        async with db_pool.acquire() as conn, conn.transaction():
            await record_outcome(conn, source_id, _HARD)
            # Hold the lock long enough that the other writer has to wait on it.
            await asyncio.sleep(0.05)

    await asyncio.gather(_one(), _one(), _one())

    row = await _row(db_pool, source_id)
    assert (row["health_status"], row["consecutive_failures"]) == ("down", 3)


async def test_an_on_demand_probe_never_takes_a_source_down(db_pool, make_source):
    """Sources are shared across orgs: one org's re-checks must not stop collection."""
    source_id = await make_source()
    await _set(db_pool, source_id, "degraded", 2)

    async with db_pool.acquire() as conn:
        transition = await record_outcome(conn, source_id, _HARD, may_go_down=False)

    assert transition is not None
    assert (transition.current, transition.consecutive_failures) == ("degraded", 2)
    assert (await _row(db_pool, source_id))["health_error"] == "connection refused"


async def test_failures_within_the_window_count_once(db_pool, make_source, monkeypatch):
    """A source on three topics reached three times in one cycle loses one, not three."""
    from anveshak import source_health

    monkeypatch.setattr(source_health._settings, "source_health_failure_window_s", 600)
    source_id = await make_source()

    transitions = [await _record(db_pool, source_id, _HARD) for _ in range(3)]

    assert [(t.current, t.consecutive_failures) for t in transitions] == [
        ("degraded", 1),
        ("degraded", 1),
        ("degraded", 1),
    ]


async def test_a_failure_after_the_window_counts_again(db_pool, make_source, monkeypatch):
    from anveshak import source_health

    monkeypatch.setattr(source_health._settings, "source_health_failure_window_s", 600)
    source_id = await make_source()
    await _record(db_pool, source_id, _HARD)
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE sources SET last_checked_at = NOW() - interval '11 minutes' WHERE id = $1",
            source_id,
        )

    transition = await _record(db_pool, source_id, _HARD)

    assert transition is not None
    assert transition.consecutive_failures == 2


async def test_an_uncounted_failure_leaves_a_down_source_down(db_pool, make_source, monkeypatch):
    from anveshak import source_health

    monkeypatch.setattr(source_health._settings, "source_health_failure_window_s", 600)
    source_id = await make_source()
    await _set(db_pool, source_id, "down", 3)
    async with db_pool.acquire() as conn:
        await conn.execute("UPDATE sources SET last_checked_at = NOW() WHERE id = $1", source_id)

    transition = await _record(db_pool, source_id, _HARD)

    assert transition is not None
    assert (transition.current, transition.consecutive_failures) == ("down", 3)


async def test_a_failing_on_demand_probe_leaves_a_down_source_down(db_pool, make_source):
    """Not counting a failure must not count as a recovery either."""
    source_id = await make_source()
    await _set(db_pool, source_id, "down", 3)

    async with db_pool.acquire() as conn:
        transition = await record_outcome(conn, source_id, _HARD, may_go_down=False)

    assert transition is not None
    assert (transition.current, transition.consecutive_failures) == ("down", 3)
    assert not transition.recovered
