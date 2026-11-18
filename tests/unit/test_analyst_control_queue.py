"""Analyst control jobs run on their own queue and worker.

Issue #70: with ANALYST_MAX_JOBS=1 every analyst job shared one slot. One CPU
Ollama call (suggest_source_types_job) held it for minutes while 5,000
analyse_content jobs waited, and bind_situations_job waited behind all of them.
Content analysis now owns `arq:analyst`; everything else, including every cron,
runs on `arq:analyst-control` in its own worker.

pytest.mark.unit - imports and config files only.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml
from anveshak.jobs import ANALYST_CONTROL_QUEUE, ANALYST_QUEUE

pytestmark = pytest.mark.unit


def _repo_root() -> Path:
    p = Path(__file__).resolve()
    while not (p / "sdk" / "anveshak").is_dir():
        p = p.parent
    return p


ROOT = _repo_root()

CONTROL_JOBS = {
    "run_clustering",
    "generate_cluster_label",
    "score_cluster_stance",
    "detect_candidate_topics_job",
    "confirm_mobilization_job",
    "update_source_credibility",
    "backfill_topic_job",
    "backfill_all_topics",
    "run_cross_verification",
    "bind_situations_job",
    "name_situation_job",
    "backfill_relevance_scores",
    "suggest_source_types_job",
    "backfill_geocoding",
    "run_contradiction_scoring",
}


def _names(settings: type) -> set[str]:
    return {str(getattr(f, "name", None) or f.__name__) for f in settings.functions}


def test_queues_are_distinct() -> None:
    assert ANALYST_QUEUE == "arq:analyst"
    assert ANALYST_CONTROL_QUEUE == "arq:analyst-control"


def test_content_worker_runs_only_content_analysis() -> None:
    """Content analysis and the translation chunks it chains, nothing else.

    translate_chunk shares the queue so a long item's chunks interleave with
    new items in the worker that already holds NLLB, rather than needing a
    second resident copy of the model.
    """
    from anveshak.analyst.jobs import WorkerSettings

    assert WorkerSettings.queue_name == ANALYST_QUEUE
    assert _names(WorkerSettings) == {"analyse_content", "translate_chunk"}
    assert getattr(WorkerSettings, "cron_jobs", []) == []


def test_control_worker_runs_every_other_analyst_job() -> None:
    from anveshak.analyst.jobs import ControlWorkerSettings

    assert ControlWorkerSettings.queue_name == ANALYST_CONTROL_QUEUE
    assert _names(ControlWorkerSettings) == CONTROL_JOBS - {"run_contradiction_scoring"}
    crons = {c.name for c in ControlWorkerSettings.cron_jobs}
    assert crons == {
        "cron:run_contradiction_scoring",
        "cron:update_source_credibility",
        "cron:backfill_all_topics",
        "cron:detect_candidate_topics_job",
        "cron:backfill_geocoding",
    }


def test_control_worker_concurrency_comes_from_settings() -> None:
    from anveshak.analyst.jobs import ControlWorkerSettings
    from anveshak.analyst.settings import settings

    assert ControlWorkerSettings.max_jobs == settings.analyst_control_max_jobs


def _enqueue_calls() -> list[tuple[str, str, str]]:
    """(path, job name, call text) for every literal enqueue of an analyst job."""
    call = re.compile(r"""enqueue_job\(\s*["'](\w+)["'](.*?)\n\s*\)""", re.S)
    found = []
    for base in ("services", "sdk", "scripts", "benchmark"):
        for path in (ROOT / base).rglob("*.py"):
            if "tests" in path.parts or ".venv" in path.parts:
                continue
            text = path.read_text(encoding="utf-8")
            for m in call.finditer(text):
                if m.group(1) in CONTROL_JOBS:
                    found.append((str(path.relative_to(ROOT)), m.group(1), m.group(2)))
    return found


def test_scan_finds_the_known_enqueue_sites() -> None:
    """A regex that matches nothing would pass the routing test vacuously."""
    jobs = {job for _, job, _ in _enqueue_calls()}
    assert {"bind_situations_job", "generate_cluster_label", "name_situation_job"} <= jobs


def test_every_control_job_is_enqueued_on_the_control_queue() -> None:
    wrong = [
        f"{path}: {job}"
        for path, job, args in _enqueue_calls()
        if "ANALYST_CONTROL_QUEUE" not in args and '"arq:analyst-control"' not in args
    ]
    assert wrong == [], f"control jobs enqueued off arq:analyst-control: {wrong}"


def test_situation_naming_enqueues_on_the_control_queue() -> None:
    """It enqueues through the NAME_JOB constant, which the scan above cannot see."""
    source = (ROOT / "services/analyst/anveshak/analyst/situation_naming.py").read_text()
    assert "_queue_name=ANALYST_CONTROL_QUEUE" in source
    assert "_queue_name=ANALYST_QUEUE" not in source


def _compose() -> dict:
    return yaml.safe_load((ROOT / "infra/compose.yml").read_text())["services"]


def test_compose_runs_the_control_worker() -> None:
    svc = _compose()["analyse-control-worker"]
    assert "anveshak.analyst.jobs.ControlWorkerSettings" in svc["command"]
    assert ANALYST_CONTROL_QUEUE in svc["healthcheck"]["test"]
    env = svc["environment"]
    assert "ANALYST_CONTROL_MAX_JOBS" in env
    assert "METRICS_PORT" in env


def test_control_worker_shares_the_content_worker_configuration() -> None:
    """Both import the same settings; a variable missing from one silently defaults."""
    services = _compose()
    content = set(services["analyse-worker"]["environment"])
    control = set(services["analyse-control-worker"]["environment"])
    assert content - control == {"ANALYST_MAX_JOBS"} or content - control == set()


def _k3s_docs(name: str) -> list[dict]:
    return [d for d in yaml.safe_load_all((ROOT / "infra/k3s" / name).read_text()) if d]


def test_k3s_runs_the_control_worker() -> None:
    """Without a consumer on k3s, binding, naming and every analyst cron stop silently."""
    deployments = {
        d["metadata"]["name"]: d for d in _k3s_docs("analyst.yml") if d["kind"] == "Deployment"
    }
    container = deployments["analyse-control-worker"]["spec"]["template"]["spec"]["containers"][0]
    assert "anveshak.analyst.jobs.ControlWorkerSettings" in container["command"]


def test_k3s_network_policy_admits_the_control_worker_wherever_the_content_worker_goes() -> None:
    """It reaches the same Postgres, Redis and Ollama, so it needs the same policy entries."""
    text = (ROOT / "infra/k3s/networkpolicy.yml").read_text()
    assert text.count("app: analyse-control-worker") == text.count("app: analyse-worker")
    assert text.count("- analyse-control-worker") == text.count("- analyse-worker")
