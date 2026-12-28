"""Redis must never evict a key on its own.

pytest.mark.unit - reads files and mocks Redis, no external dependencies.

Redis holds state that has no other copy: the X monthly read counter (rule 11),
the other quota counters, queued ARQ job payloads, and the WhatsApp buffer.
Both the X counter and ARQ job payloads carry a TTL, so `volatile-lru` evicts
them just as `allkeys-lru` does. Only `noeviction` keeps them, by refusing the
write with an OOM error instead of dropping a key silently.

The cost of `noeviction` is that nothing makes room on its own, so every
cache-like key must carry its own TTL. These tests pin both halves.

See: docs/redis_connection_plan.md section 2.1.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILES = [REPO_ROOT / "infra/compose.yml", REPO_ROOT / "infra/compose.prod.yml"]
K3S_REDIS = REPO_ROOT / "infra/k3s/redis.yml"
ALERTS = REPO_ROOT / "infra/configs/prometheus/rules/anveshak_alerts.yml"

# redis.conf: k/m/g are powers of 1000, kb/mb/gb are powers of 1024.
_REDIS_UNITS = {"": 1, "k": 1000, "m": 1000**2, "g": 1000**3}
_REDIS_UNITS |= {"b": 1, "kb": 1024, "mb": 1024**2, "gb": 1024**3}
# Docker mem_limit: b/k/m/g are binary units.
_DOCKER_UNITS = {"": 1, "b": 1, "k": 1024, "m": 1024**2, "g": 1024**3}
_K8S_UNITS = {"Ki": 1024, "Mi": 1024**2, "Gi": 1024**3}

# maxmemory must leave this much of the container limit for memory Redis does
# not count against maxmemory: fragmentation, client and AOF buffers, and the
# copy-on-write pages of a BGSAVE or AOF-rewrite fork.
MAX_MEMORY_FRACTION_OF_LIMIT = 0.65


def _redis_bytes(value: str) -> int:
    """Parse a redis.conf memory size such as `400mb`."""
    match = re.fullmatch(r"(\d+)([a-z]*)", value.lower())
    assert match, f"unparseable redis memory size {value!r}"
    number, unit = match.groups()
    assert unit in _REDIS_UNITS, f"unknown redis memory unit {unit!r}"
    return int(number) * _REDIS_UNITS[unit]


def _docker_bytes(value: str) -> int:
    """Parse a Docker Compose mem_limit such as `512m`."""
    match = re.fullmatch(r"(\d+)([a-z]?)", value.lower())
    assert match, f"unparseable docker memory size {value!r}"
    number, unit = match.groups()
    return int(number) * _DOCKER_UNITS[unit]


def _k8s_bytes(value: str) -> int:
    match = re.fullmatch(r"(\d+)(Ki|Mi|Gi)", value)
    assert match, f"unparseable k8s memory quantity {value!r}"
    return int(match.group(1)) * _K8S_UNITS[match.group(2)]


def _flags(argv: list[str]) -> dict[str, list[str]]:
    """Group a redis-server argv into {flag: [values...]}, keeping repeats."""
    flags: dict[str, list[str]] = {}
    current: str | None = None
    for token in argv:
        if token.startswith("--"):
            current = token[2:]
            flags.setdefault(current, [])
        elif current is not None:
            flags[current].append(token)
    return flags


def _compose_redis_flags(path: Path) -> dict[str, list[str]]:
    service = yaml.safe_load(path.read_text())["services"]["redis"]
    command = service["command"]
    argv = command.split() if isinstance(command, str) else list(command)
    assert argv[0] == "redis-server", f"{path.name}: redis command must start with redis-server"
    return _flags(argv[1:])


def _k3s_redis() -> tuple[dict, dict]:
    docs = [d for d in yaml.safe_load_all(K3S_REDIS.read_text()) if d]
    deployment = next(d for d in docs if d["kind"] == "Deployment")
    pod = deployment["spec"]["template"]["spec"]
    return pod, pod["containers"][0]


def _k3s_redis_flags() -> dict[str, list[str]]:
    _, container = _k3s_redis()
    argv = list(container.get("args", []))
    assert argv and argv[0] == "redis-server", "k3s redis must run redis-server with flags"
    return _flags(argv[1:])


class TestEvictionPolicy:
    @pytest.mark.parametrize("path", COMPOSE_FILES, ids=lambda p: p.name)
    def test_compose_redis_never_evicts(self, path: Path) -> None:
        flags = _compose_redis_flags(path)
        assert flags.get("maxmemory-policy") == ["noeviction"], path.name

    def test_k3s_redis_never_evicts(self) -> None:
        assert _k3s_redis_flags().get("maxmemory-policy") == ["noeviction"]

    def test_k3s_redis_matches_prod_compose(self) -> None:
        """k3s has no ${VAR} interpolation, so it must restate prod compose."""
        prod = _compose_redis_flags(REPO_ROOT / "infra/compose.prod.yml")
        assert _k3s_redis_flags() == prod

    def test_k3s_redis_keeps_the_image_entrypoint(self) -> None:
        """A k8s `command` replaces ENTRYPOINT, which skips the chown of /data
        and the drop from root to the redis user. Flags belong in `args`."""
        _, container = _k3s_redis()
        assert "command" not in container


class TestMemoryHeadroom:
    """maxmemory must sit below the container limit, or the kernel OOMKills
    Redis before Redis refuses a write, and the refusal never happens."""

    @pytest.mark.parametrize("path", COMPOSE_FILES, ids=lambda p: p.name)
    def test_compose_maxmemory_below_mem_limit(self, path: Path) -> None:
        service = yaml.safe_load(path.read_text())["services"]["redis"]
        limit = _docker_bytes(service["mem_limit"])
        maxmemory = _redis_bytes(_compose_redis_flags(path)["maxmemory"][0])
        assert maxmemory <= MAX_MEMORY_FRACTION_OF_LIMIT * limit, path.name

    def test_k3s_maxmemory_below_container_limit(self) -> None:
        _, container = _k3s_redis()
        limit = _k8s_bytes(container["resources"]["limits"]["memory"])
        maxmemory = _redis_bytes(_k3s_redis_flags()["maxmemory"][0])
        assert maxmemory <= MAX_MEMORY_FRACTION_OF_LIMIT * limit


class TestK3sPersistence:
    def test_k3s_redis_data_is_on_a_pvc(self) -> None:
        """Without a PVC the AOF dies with the pod, and the X counter resets
        to zero on every restart, which breaks rule 11 by another route."""
        pod, container = _k3s_redis()
        assert _k3s_redis_flags().get("appendonly") == ["yes"]
        mounts = {m["name"]: m["mountPath"] for m in container["volumeMounts"]}
        volumes = {v["name"]: v for v in pod["volumes"]}
        data = next(name for name, path in mounts.items() if path == "/data")
        claim = volumes[data]["persistentVolumeClaim"]["claimName"]
        docs = [d for d in yaml.safe_load_all(K3S_REDIS.read_text()) if d]
        claims = {d["metadata"]["name"] for d in docs if d["kind"] == "PersistentVolumeClaim"}
        assert claim in claims


class TestAlerts:
    @staticmethod
    def _rules() -> dict[str, dict]:
        groups = yaml.safe_load(ALERTS.read_text())["groups"]
        return {r["alert"]: r for g in groups for r in g["rules"] if "alert" in r}

    def test_memory_pressure_alert_exists(self) -> None:
        """noeviction turns a full Redis into refused writes, so warn first."""
        expr = self._rules()["RedisMemoryHigh"]["expr"]
        assert "redis_memory_used_bytes" in expr
        assert "redis_memory_max_bytes" in expr

    def test_refused_write_alert_exists(self) -> None:
        """The failure noeviction introduces is a refused write, so alert on it."""
        rule = self._rules()["RedisWritesRefused"]
        assert 'redis_errors_total{err="OOM"}' in rule["expr"]
        assert rule["labels"]["severity"] == "critical"

    def test_metrics_down_alert_exists(self) -> None:
        """Without it, every Redis alert goes quiet when the exporter stops."""
        expr = self._rules()["RedisMetricsDown"]["expr"]
        assert 'up{job="redis"}' in expr
        assert "redis_up" in expr

    def test_eviction_alert_exists(self) -> None:
        """Any eviction means the policy drifted off noeviction."""
        rule = self._rules()["RedisKeysEvicted"]
        assert "redis_evicted_keys_total" in rule["expr"]
        assert rule["labels"]["severity"] == "critical"


class TestCacheKeysCarryTtl:
    """Under noeviction a cache key without a TTL stays forever.

    The geocode cache's own TTL behaviour is tested in test_geocoding_cache.py.
    This pins that the TTL cannot be configured away.
    """

    @pytest.mark.parametrize("ttl", [0, -1])
    def test_geocode_cache_ttl_must_be_positive(self, ttl: int) -> None:
        from anveshak.analyst.settings import AnalystSettings

        with pytest.raises(ValidationError):
            AnalystSettings(geocode_cache_ttl_s=ttl)
