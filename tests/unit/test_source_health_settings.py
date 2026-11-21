"""Source health settings must not defeat each other (docs/source_health_plan.md)."""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

# check_all_source_health runs once a day, at 02:00 UTC.
_DAILY_PROBE_PERIOD_H = 24


def test_the_recovery_probe_runs_more_often_than_the_daily_probe():
    """Otherwise a short outage hides a down source for as long as a day."""
    from anveshak.scraper.settings import settings

    assert settings.source_health_recovery_interval_min < _DAILY_PROBE_PERIOD_H * 60
    assert settings.source_health_recovery_interval_min < (
        settings.source_health_probe_stale_after_h * 60
    )


def test_a_source_the_daily_probe_reached_is_stale_by_its_next_run():
    """At 24 hours a source probed at 02:00:05 is not stale at 02:00:00 the next day."""
    from anveshak.scraper.settings import settings

    assert 0 < settings.source_health_probe_stale_after_h < _DAILY_PROBE_PERIOD_H


def test_the_down_threshold_allows_a_transient_failure():
    from anveshak.source_health_settings import SourceHealthSettings

    assert SourceHealthSettings().source_health_down_after_failures >= 2


def test_the_recovery_cron_runs_on_the_configured_interval():
    from anveshak.scraper.jobs import WorkerSettings, check_down_source_health

    [job] = [j for j in WorkerSettings.cron_jobs if j.coroutine is check_down_source_health]
    assert job.minute == {0}
    assert job.hour == set(range(24))


@pytest.mark.parametrize(
    ("interval", "expected"),
    [
        (15, {"minute": {0, 15, 30, 45}}),
        (60, {"hour": set(range(24)), "minute": {0}}),
        (180, {"hour": set(range(0, 24, 3)), "minute": {0}}),
    ],
)
def test_interval_cron_schedule(interval, expected):
    from anveshak.scraper.settings import interval_cron_schedule

    assert interval_cron_schedule(interval) == expected


@pytest.mark.parametrize("interval", [0, 7, 90, 300])
def test_an_interval_that_is_no_clock_schedule_is_refused(interval):
    from anveshak.scraper.settings import interval_cron_schedule

    with pytest.raises(ValueError, match="SOURCE_HEALTH_RECOVERY_INTERVAL_MIN"):
        interval_cron_schedule(interval)


def test_a_bad_recovery_interval_is_refused_when_settings_load(monkeypatch):
    """Refused at load, with the variable named, rather than at cron build time."""
    from anveshak.scraper.settings import ScraperSettings
    from pydantic import ValidationError

    monkeypatch.setenv("SOURCE_HEALTH_RECOVERY_INTERVAL_MIN", "90")
    with pytest.raises(ValidationError, match="SOURCE_HEALTH_RECOVERY_INTERVAL_MIN"):
        ScraperSettings()


def test_a_recovery_run_ends_before_the_next_one_starts():
    from anveshak.scraper.jobs import WorkerSettings, check_down_source_health
    from anveshak.scraper.settings import settings

    [job] = [j for j in WorkerSettings.cron_jobs if j.coroutine is check_down_source_health]
    assert job.timeout_s is not None
    assert job.timeout_s < settings.source_health_recovery_interval_min * 60


def test_each_poll_cycle_can_count_a_failure():
    """A window as long as the poll interval would swallow the next cycle's failure."""
    from anveshak.scraper.settings import settings
    from anveshak.source_health_settings import SourceHealthSettings

    window = SourceHealthSettings().source_health_failure_window_s
    assert 0 < window < settings.scraper_poll_interval_s
