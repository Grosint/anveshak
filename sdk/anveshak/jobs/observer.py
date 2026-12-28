"""Make expired and failed ARQ jobs visible as a structured log line and a metric.

ARQ has no hook for these outcomes.
An expired job is one whose body outlived its TTL in the queue: ARQ logs
`job <id> expired` as a plain line, stores a failed result and moves on, and
`on_job_end` never runs because the function was never looked up.
A failed job reaches `on_job_end` with no result in its context.
So the observer reads ARQ's own records on the `arq.worker` logger.
`tests/unit/test_arq_outcome_observer.py` pins these messages against ARQ's
source, so an upgrade that rewords them fails a test instead of going quiet.

Issue #70: 5,200 jobs sat in `arq:analyst` and expired unseen for a day.
"""

from __future__ import annotations

import logging
from typing import Any

import structlog

log = structlog.get_logger(__name__)

ARQ_WORKER_LOGGER = "arq.worker"

# The format strings ARQ passes to its logger, matched before formatting.
ARQ_EXPIRED_MSG = "job %s expired"
ARQ_FAILED_MSG = "%6.2fs ! %s failed, %s: %s"
ARQ_MAX_RETRIES_MSG = "%6.2fs ! %s max retries %d exceeded"


def _function_name(ref: str) -> str:
    """ARQ's ref is `<job_id>:<function>`, or `cron:<function>` for a cron job.

    A job id may itself contain colons (`analyse_content:<item id>`), so the
    function is whatever follows the last one.
    """
    if ref.startswith("cron:"):
        return ref
    return ref.rsplit(":", 1)[-1]


class _ArqOutcomeHandler(logging.Handler):
    def __init__(self, queue_name: str, expired_counter: Any, failed_counter: Any) -> None:
        super().__init__(level=logging.WARNING)
        self.queue_name = queue_name
        self.expired_counter = expired_counter
        self.failed_counter = failed_counter

    def emit(self, record: logging.LogRecord) -> None:
        args: tuple[object, ...] = record.args if isinstance(record.args, tuple) else ()
        try:
            if record.msg == ARQ_EXPIRED_MSG:
                job_id = args[0] if args else "unknown"
                self.expired_counter.labels(queue=self.queue_name).inc()
                log.warning("arq.job_expired", queue=self.queue_name, job_id=job_id)
            elif record.msg in (ARQ_FAILED_MSG, ARQ_MAX_RETRIES_MSG):
                ref = str(args[1]) if len(args) > 1 else "unknown"
                function = _function_name(ref)
                self.failed_counter.labels(job_name=function).inc()
                log.warning("arq.job_failed", queue=self.queue_name, job=function)
        except Exception:
            self.handleError(record)


def observe_arq_outcomes(queue_name: str, *, expired_counter: Any, failed_counter: Any) -> None:
    """Count expired and failed jobs on this worker's queue.

    Call once from the worker's on_startup, after ARQ has configured logging.
    `expired_counter` is labelled by `queue`, `failed_counter` by `job_name`.
    Installing again replaces the previous observer, so nothing counts twice.
    """
    arq_log = logging.getLogger(ARQ_WORKER_LOGGER)
    for handler in list(arq_log.handlers):
        if isinstance(handler, _ArqOutcomeHandler):
            arq_log.removeHandler(handler)
    arq_log.addHandler(_ArqOutcomeHandler(queue_name, expired_counter, failed_counter))
    # ARQ's CLI sets this logger to INFO; a bare import leaves it at WARNING
    # through the root logger, which still passes the records read here.
    log.info("arq.outcome_observer.installed", queue=queue_name)
