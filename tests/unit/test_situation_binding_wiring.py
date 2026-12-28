"""Situation Binding is registered and chained after clustering - issue #60.

A binding job nothing enqueues leaves every Topic with no Situations and no
error. These tests drive run_clustering with the database and Redis mocked and
assert what it enqueues.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

pytestmark = pytest.mark.unit


def _enqueued(redis: AsyncMock, name: str) -> list[tuple]:
    return [c.args for c in redis.enqueue_job.call_args_list if c.args[0] == name]


async def _run_clustering(cluster_ids: list[str], reference_time: str | None = None):
    from anveshak.analyst import jobs

    redis = AsyncMock()
    with (
        patch.object(jobs, "_run_clustering", AsyncMock(return_value=cluster_ids)),
        patch("arq.create_pool", AsyncMock(return_value=redis)),
        patch("anveshak.analyst.labeller.check_label_staleness", AsyncMock(return_value=False)),
        patch.object(jobs, "parse_reference_time", lambda raw: raw),
    ):
        await jobs.run_clustering({"db_pool": object()}, "topic-1", reference_time)
    return redis


def test_the_worker_registers_the_binding_job():
    from anveshak.analyst.jobs import ControlWorkerSettings

    names = {
        getattr(f, "name", None) or getattr(f, "coroutine", f).__name__
        for f in ControlWorkerSettings.functions
    }
    assert "bind_situations_job" in names


async def test_clustering_chains_binding_for_its_topic():
    redis = await _run_clustering(["cluster-1", "cluster-2"])

    assert _enqueued(redis, "bind_situations_job") == [("bind_situations_job", "topic-1", None)]


async def test_a_replay_stage_hands_its_reference_time_to_binding():
    stage = "2026-07-30T09:00:00+00:00"

    redis = await _run_clustering(["cluster-1"], reference_time=stage)

    assert _enqueued(redis, "bind_situations_job") == [("bind_situations_job", "topic-1", stage)]


async def test_a_pass_that_formed_no_clusters_does_not_enqueue_binding():
    redis = await _run_clustering([])

    assert _enqueued(redis, "bind_situations_job") == []
