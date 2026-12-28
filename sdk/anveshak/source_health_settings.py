"""Settings for source health, anveshak.source_health.

A settings class in the SDK rather than a field on a service settings object,
because three services record health - the api's probe, the scraper's scrapes
and probes, and the social collectors - and none of them owns the rules.
"""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class SourceHealthSettings(BaseSettings):
    """The thresholds of the health transition rules."""

    # Hard failures in a row that mark a source down. A down source is left
    # out of every scrape until a probe or a scrape reaches it again.
    source_health_down_after_failures: int = Field(default=3, ge=1)
    # Seconds after a contact within which another hard failure is not counted
    # again. A source on several topics is reached once per topic job, so
    # without this one outage in one poll cycle would count once per topic.
    # Under the scraper's poll interval (SCRAPER_POLL_INTERVAL_S, 900), so
    # each cycle still counts.
    source_health_failure_window_s: int = Field(default=600, ge=0)

    model_config = SettingsConfigDict(env_prefix="", case_sensitive=False, extra="ignore")
