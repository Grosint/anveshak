"""structlog.testing.capture_logs sees every logger, whatever ran first.

pytest.mark.unit -- no external dependencies.

Service modules call configure_logging() at import time, and it configures
structlog with cache_logger_on_first_use=True. A module logger first used after
one such call keeps that call's processor list for good. The next service
module imported replaces the list, and capture_logs() swaps its capturing
processor into the new list only, so the cached logger is never captured. Which test ran first decided whether a log assertion passed,
so tests like TestTruncatedAnswer failed under xdist depending on which files
shared a worker. tests/conftest.py turns logger caching off for the test run.
"""

from __future__ import annotations

import logging

import pytest
import structlog
from anveshak.logging import configure_logging
from structlog.testing import capture_logs

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _restore_logging():
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)
    structlog.reset_defaults()


def test_capture_logs_sees_a_logger_cached_before_another_service_configured():
    """Two service modules imported in one worker: the second replaces the pipeline."""
    configure_logging("reporter")
    log = structlog.get_logger("log-capture-isolation-probe")
    log.info("probe.first_use")
    configure_logging("scraper-worker")

    with capture_logs() as logs:
        log.info("probe.captured")

    assert [entry["event"] for entry in logs] == ["probe.captured"]
