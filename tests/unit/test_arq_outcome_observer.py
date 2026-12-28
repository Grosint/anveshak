"""An expired or failed ARQ job produces a structured log line and a metric.

Issue #70: ARQ logs `job <id> expired` as a plain line and nothing counted it.
The `on_job_result` hook the workers defined is not an ARQ setting, so ARQ
dropped it silently and `arq_jobs_failed_total` never moved either.
ARQ offers no hook for these outcomes, so the observer reads ARQ's own log
records. The pin on ARQ's source below fails loudly if an upgrade rewords them.

pytest.mark.unit - no external dependencies.
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Iterator

import arq.worker
import pytest
from anveshak.jobs import analyse_content_job_id
from anveshak.jobs.observer import (
    ARQ_EXPIRED_MSG,
    ARQ_FAILED_MSG,
    ARQ_MAX_RETRIES_MSG,
    observe_arq_outcomes,
)
from prometheus_client import CollectorRegistry, Counter
from structlog.testing import capture_logs

pytestmark = pytest.mark.unit

_ARQ_LOG = logging.getLogger("arq.worker")


@pytest.fixture
def counters() -> Iterator[tuple[CollectorRegistry, Counter, Counter]]:
    registry = CollectorRegistry()
    expired = Counter("arq_jobs_expired_total", "x", ["queue"], registry=registry)
    failed = Counter("arq_jobs_failed_total", "x", ["job_name"], registry=registry)
    before = list(_ARQ_LOG.handlers)
    yield registry, expired, failed
    _ARQ_LOG.handlers[:] = before


def _value(registry: CollectorRegistry, name: str, labels: dict[str, str]) -> float:
    return registry.get_sample_value(name, labels) or 0.0


def test_arq_still_logs_the_messages_the_observer_reads() -> None:
    source = inspect.getsource(arq.worker.Worker.run_job)
    for msg in (ARQ_EXPIRED_MSG, ARQ_FAILED_MSG, ARQ_MAX_RETRIES_MSG):
        assert repr(msg) in source, f"arq no longer logs {msg!r}; update the observer"


def test_expired_job_is_counted_per_queue_and_logged(counters) -> None:
    registry, expired, failed = counters
    observe_arq_outcomes("arq:analyst", expired_counter=expired, failed_counter=failed)

    with capture_logs() as logs:
        _ARQ_LOG.warning(ARQ_EXPIRED_MSG, "abc123")

    assert _value(registry, "arq_jobs_expired_total", {"queue": "arq:analyst"}) == 1.0
    assert {
        "event": "arq.job_expired",
        "queue": "arq:analyst",
        "job_id": "abc123",
        "log_level": "warning",
    } in logs


def test_failed_job_is_counted_by_function_name(counters) -> None:
    registry, expired, failed = counters
    observe_arq_outcomes("arq:analyst", expired_counter=expired, failed_counter=failed)

    try:
        raise TimeoutError
    except TimeoutError as e:
        _ARQ_LOG.exception(ARQ_FAILED_MSG, 300.0, "abc123:analyse_content", "TimeoutError", e)

    assert _value(registry, "arq_jobs_failed_total", {"job_name": "analyse_content"}) == 1.0


def test_cron_failure_ref_is_the_function_name(counters) -> None:
    """A cron job's ref has no job id prefix."""
    registry, expired, failed = counters
    observe_arq_outcomes("arq:analyst", expired_counter=expired, failed_counter=failed)

    _ARQ_LOG.error(ARQ_FAILED_MSG, 1.0, "cron:backfill_all_topics", "ValueError", "x")

    labels = {"job_name": "cron:backfill_all_topics"}
    assert _value(registry, "arq_jobs_failed_total", labels) == 1.0


def test_max_retries_exceeded_counts_as_failed(counters) -> None:
    registry, expired, failed = counters
    observe_arq_outcomes("arq:analyst", expired_counter=expired, failed_counter=failed)

    _ARQ_LOG.warning(ARQ_MAX_RETRIES_MSG, 1.0, "abc123:analyse_content", 3)

    assert _value(registry, "arq_jobs_failed_total", {"job_name": "analyse_content"}) == 1.0


def test_installing_twice_counts_once(counters) -> None:
    registry, expired, failed = counters
    observe_arq_outcomes("arq:analyst", expired_counter=expired, failed_counter=failed)
    observe_arq_outcomes("arq:analyst", expired_counter=expired, failed_counter=failed)

    _ARQ_LOG.warning(ARQ_EXPIRED_MSG, "abc123")

    assert _value(registry, "arq_jobs_expired_total", {"queue": "arq:analyst"}) == 1.0


def test_unrelated_arq_lines_are_ignored(counters) -> None:
    registry, expired, failed = counters
    observe_arq_outcomes("arq:analyst", expired_counter=expired, failed_counter=failed)

    _ARQ_LOG.warning("job %s, function %r not found", "abc123", "nope")

    assert _value(registry, "arq_jobs_expired_total", {"queue": "arq:analyst"}) == 0.0


@pytest.mark.parametrize(
    "module",
    [
        "anveshak.analyst.jobs",
        "anveshak.scraper.jobs",
        "anveshak.social.jobs",
        "anveshak.vision.jobs",
        "anveshak.reporter.worker",
    ],
)
def test_no_worker_defines_settings_arq_ignores(module: str) -> None:
    """ARQ silently drops a WorkerSettings attribute it does not know."""
    import importlib

    settings = importlib.import_module(module).WorkerSettings
    known = set(inspect.signature(arq.worker.Worker).parameters)
    unknown = {k for k in vars(settings) if not k.startswith("_") and k not in known}
    assert unknown == set(), f"{module}.WorkerSettings has attributes arq ignores: {unknown}"


def test_job_id_with_colons_still_labels_by_function(counters) -> None:
    """analyse_content job ids are `analyse_content:<item id>`; one series per item would be unbounded."""
    registry, expired, failed = counters
    observe_arq_outcomes("arq:analyst", expired_counter=expired, failed_counter=failed)
    ref = f"{analyse_content_job_id('ci-1')}:analyse_content"

    _ARQ_LOG.error(ARQ_FAILED_MSG, 1.0, ref, "TimeoutError", "x")

    assert _value(registry, "arq_jobs_failed_total", {"job_name": "analyse_content"}) == 1.0
