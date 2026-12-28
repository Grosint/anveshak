"""anveshak.source_health value objects. The transition SQL is pinned in
tests/integration/test_source_health_record.py against the real schema."""

from __future__ import annotations

import pytest
from anveshak.source_health import (
    MAX_HEALTH_ERROR_CHARS,
    SQL_RECORD_OUTCOME,
    HealthOutcome,
    HealthTransition,
    clean_health_error,
)

pytestmark = pytest.mark.unit


def test_constructors_set_the_failure_kind():
    assert HealthOutcome.healthy() == HealthOutcome("healthy")
    assert HealthOutcome.hard("timeout").hard_failure
    assert not HealthOutcome.soft("paywall").hard_failure


def test_a_failure_must_carry_its_reason():
    with pytest.raises(ValueError):
        HealthOutcome("degraded")


def test_a_healthy_outcome_carries_no_error():
    with pytest.raises(ValueError):
        HealthOutcome("healthy", error="x")
    with pytest.raises(ValueError):
        HealthOutcome("healthy", hard_failure=True)


def test_the_reason_is_bounded_for_the_analyst():
    assert len(HealthOutcome.hard("x" * 5000).error or "") == MAX_HEALTH_ERROR_CHARS
    assert len(HealthOutcome.soft("x" * 5000).error or "") == MAX_HEALTH_ERROR_CHARS


@pytest.mark.parametrize(
    ("previous", "current", "tripped", "recovered"),
    [
        ("healthy", "down", True, False),
        ("degraded", "down", True, False),
        ("down", "down", False, False),
        ("down", "healthy", False, True),
        ("down", "degraded", False, False),
        ("unverified", "healthy", False, False),
    ],
)
def test_transition_flags(previous, current, tripped, recovered):
    transition = HealthTransition(previous=previous, current=current, consecutive_failures=0)
    assert transition.tripped is tripped
    assert transition.recovered is recovered


def test_the_count_is_computed_in_sql_not_read_back():
    """Rule from the plan: a Python read-increment-write loses a concurrent failure."""
    sql = " ".join(SQL_RECORD_OUTCOME.split())
    assert "consecutive_failures + 1" in sql
    assert "FOR UPDATE" in sql
    assert "make_interval(secs => $6::int)" in sql


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "proxy socks5://user:s3cret@tor-proxy:9050 refused",
            "proxy socks5://tor-proxy:9050 refused",
        ),
        (
            "HTTP 403 for https://feed.example.com/rss?api_key=abc123&x=1",
            "HTTP 403 for https://feed.example.com/rss",
        ),
        ("line one\nline two\x00", "line one line two"),
        ("connection refused", "connection refused"),
    ],
)
def test_the_reason_an_analyst_reads_carries_no_credentials(raw, expected):
    assert clean_health_error(raw) == expected
    assert HealthOutcome.hard(raw).error == expected
