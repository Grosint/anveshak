"""Every ARQ worker serves its metrics, and Prometheus scrapes them.

Issue #70: the expired-job counter lives in the worker process. Only the
reporter worker started a metrics server, so the analyst, scraper, social and
vision workers counted into registries nothing could read.

pytest.mark.unit - reads config files only.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit


def _repo_root() -> Path:
    p = Path(__file__).resolve()
    while not (p / "sdk" / "anveshak").is_dir():
        p = p.parent
    return p


ROOT = _repo_root()

WORKERS = [
    "scrape-web-worker",
    "scrape-social-worker",
    "analyse-worker",
    "analyse-control-worker",
    "analyse-vision-worker",
    "report-worker",
]


def _compose() -> dict:
    return yaml.safe_load((ROOT / "infra/compose.yml").read_text())["services"]


def _scrape_targets() -> set[str]:
    cfg = yaml.safe_load((ROOT / "infra/configs/prometheus/prometheus.yml").read_text())
    static = {
        t
        for job in cfg["scrape_configs"]
        for sc in job.get("static_configs", [])
        for t in sc["targets"]
    }
    discovered = {
        f"{name}:{sd['port']}"
        for job in cfg["scrape_configs"]
        for sd in job.get("dns_sd_configs", [])
        for name in sd["names"]
    }
    return static | discovered


def _worker_port(service: str) -> str:
    env = _compose()[service].get("environment", {})
    port = env.get("METRICS_PORT")
    assert port is not None, f"{service} sets no METRICS_PORT"
    return str(port)


@pytest.mark.parametrize("service", WORKERS)
def test_worker_names_its_metrics_port(service: str) -> None:
    _worker_port(service)


@pytest.mark.parametrize("service", WORKERS)
def test_prometheus_scrapes_the_worker(service: str) -> None:
    assert f"{service}:{_worker_port(service)}" in _scrape_targets()


@pytest.mark.parametrize(
    ("module", "on_startup"),
    [
        ("anveshak.analyst.jobs", "_start_worker"),
        ("anveshak.scraper.jobs", "on_startup"),
        ("anveshak.social.jobs", "startup"),
        ("anveshak.vision.jobs", "on_startup"),
        ("anveshak.reporter.worker", "startup"),
    ],
)
def test_worker_startup_starts_a_metrics_server(module: str, on_startup: str) -> None:
    import importlib
    import inspect

    source = inspect.getsource(getattr(importlib.import_module(module), on_startup))
    assert "start_http_server(" in source, f"{module}.{on_startup} serves no metrics"


def test_an_expiring_job_alerts() -> None:
    rules = (ROOT / "infra/configs/prometheus/rules/anveshak_alerts.yml").read_text()
    assert "arq_jobs_expired_total" in rules
