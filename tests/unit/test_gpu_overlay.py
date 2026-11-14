"""GPU reservations are a per-VM overlay, not part of the production overlay.

pytest.mark.unit -- reads files and runs make in dry mode. No docker is touched.

A preprod VM with no GPU must run the same stack as production. Docker refuses
to create a container that reserves an nvidia device on a daemon without the
nvidia runtime, so the reservations cannot sit in infra/compose.prod.yml,
which every deployment loads. They sit in infra/compose.gpu.yml, which the
Makefile adds when the VM's .env sets ANVESHAK_GPU=true.

Hardware is a fact about the VM, not about the environment, so ANVESHAK_GPU
is a host-only .env key and never a profile key. See ADR 0010.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from dotenv import dotenv_values

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
BASE = REPO_ROOT / "infra" / "compose.yml"
PROD = REPO_ROOT / "infra" / "compose.prod.yml"
GPU = REPO_ROOT / "infra" / "compose.gpu.yml"
PROFILES = sorted((REPO_ROOT / "infra" / "env").glob("*.env"))


def _services(path: Path) -> dict:
    return yaml.safe_load(path.read_text())["services"]


def _device_reservations(service: dict) -> list:
    return service.get("deploy", {}).get("resources", {}).get("reservations", {}).get("devices", [])


def _uncommented(path: Path) -> str:
    lines = path.read_text().splitlines()
    return "\n".join(line for line in lines if not line.lstrip().startswith("#"))


def _make(*args: str) -> subprocess.CompletedProcess[str]:
    if shutil.which("make") is None:
        pytest.skip("make is not installed")
    return subprocess.run(
        ["make", "-s", "--no-print-directory", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


class TestOverlayContents:
    def test_the_production_overlay_reserves_no_device(self):
        reserving = [name for name, svc in _services(PROD).items() if _device_reservations(svc)]
        assert reserving == [], f"compose.prod.yml reserves devices for {reserving}"

    def test_the_production_overlay_does_not_mention_nvidia(self):
        assert "nvidia" not in _uncommented(PROD)

    def test_the_gpu_overlay_reserves_ollama_and_vision(self):
        services = _services(GPU)
        assert {"ollama", "analyse-vision-worker"} <= set(services)
        for name, svc in services.items():
            devices = _device_reservations(svc)
            assert devices, f"{name} is in compose.gpu.yml without a device reservation"
            assert all(d.get("driver") == "nvidia" for d in devices)
            assert all("gpu" in d.get("capabilities", []) for d in devices)

    def test_the_gpu_overlay_holds_reservations_and_nothing_else(self):
        """A GPU VM and a CPU VM must differ in nothing but the device."""
        for name, svc in _services(GPU).items():
            assert set(svc) == {"deploy"}, f"{name} sets {set(svc) - {'deploy'}} in compose.gpu.yml"
            assert set(svc["deploy"]) == {"resources"}
            assert set(svc["deploy"]["resources"]) == {"reservations"}
            assert set(svc["deploy"]["resources"]["reservations"]) == {"devices"}

    def test_every_gpu_service_exists_in_the_base_file(self):
        """An overlay service missing from the base file becomes a broken service."""
        missing = set(_services(GPU)) - set(_services(BASE))
        assert not missing, f"compose.gpu.yml names services compose.yml lacks: {missing}"


class TestCpuSizingSurvivesTheProductionOverlay:
    def test_the_analyst_worker_keeps_the_base_memory_limit(self) -> None:
        """A hard limit in compose.prod.yml overrode ${ANALYST_MEM_LIMIT:-12g}.

        8g was sized for GPU, and the worker is OOM-killed on CPU at
        ANALYST_MAX_JOBS=4. tests/unit/test_analyst_memory_invariant.py pins
        the base value, so the overlay must not replace it.
        """
        assert "mem_limit" not in _services(PROD)["analyse-worker"]
        assert "${ANALYST_MEM_LIMIT" in str(_services(BASE)["analyse-worker"]["mem_limit"])


class TestTheKeyIsHostOnly:
    @pytest.mark.parametrize("path", PROFILES, ids=lambda p: p.name)
    def test_no_profile_sets_it(self, path):
        assert "ANVESHAK_GPU" not in dotenv_values(path)

    def test_it_is_documented_and_empty_in_env_example(self):
        values = dotenv_values(REPO_ROOT / ".env.example")
        assert "ANVESHAK_GPU" in values
        assert not values["ANVESHAK_GPU"], "a default would let a VM skip the choice"

    def test_compose_never_reads_it(self):
        for path in (BASE, PROD, GPU):
            assert "ANVESHAK_GPU" not in _uncommented(path), f"{path.name} reads ANVESHAK_GPU"


class TestMakefileAddsTheOverlay:
    @pytest.mark.parametrize("env", ["preprod", "production"])
    def test_false_runs_without_the_overlay(self, env):
        result = _make("print-compose", f"DEPLOY_ENV={env}", "ANVESHAK_GPU=false")
        assert result.returncode == 0, result.stderr
        assert "-f infra/compose.prod.yml" in result.stdout
        assert "compose.gpu.yml" not in result.stdout

    @pytest.mark.parametrize("env", ["preprod", "production"])
    def test_true_adds_the_overlay_after_the_production_one(self, env):
        result = _make("print-compose", f"DEPLOY_ENV={env}", "ANVESHAK_GPU=true")
        assert result.returncode == 0, result.stderr
        assert "-f infra/compose.prod.yml -f infra/compose.gpu.yml" in result.stdout

    @pytest.mark.parametrize("value", ["", "yes", "1", "TRUE"])
    def test_a_vm_must_choose_true_or_false(self, value):
        result = _make("print-compose", "DEPLOY_ENV=preprod", f"ANVESHAK_GPU={value}")
        assert result.returncode != 0
        assert "set ANVESHAK_GPU=true or ANVESHAK_GPU=false in .env" in result.stderr

    def test_a_laptop_never_gets_the_overlay(self):
        """make up-vision is the laptop GPU path; the deployment overlay is not."""
        result = _make("print-compose", "DEPLOY_ENV=", "ANVESHAK_GPU=true")
        assert result.returncode == 0, result.stderr
        assert "compose.gpu.yml" not in result.stdout

    def test_cpu_is_reported_not_silent(self):
        result = _make("gpu-check", "DEPLOY_ENV=preprod", "ANVESHAK_GPU=false")
        assert result.returncode == 0, result.stderr
        assert "for CPU" in result.stdout

    def test_true_checks_the_docker_runtime(self):
        result = _make("-n", "gpu-check", "DEPLOY_ENV=production", "ANVESHAK_GPU=true")
        assert "docker info --format '{{json .Runtimes}}'" in result.stdout
        assert "grep -q '\"nvidia\"'" in result.stdout

    def test_up_vision_refuses_on_a_vm(self) -> None:
        """compose.vision.yml reserves a GPU; on a VM that is ANVESHAK_GPU's job."""
        result = _make("up-vision", "DEPLOY_ENV=preprod", "ANVESHAK_GPU=false")
        assert result.returncode != 0
        assert "make up-prod" in result.stdout

    def test_up_prod_runs_the_check_before_starting(self):
        result = _make("-n", "up-prod", "DEPLOY_ENV=preprod", "ANVESHAK_GPU=false")
        out = result.stdout
        assert "gpu-check" in out
        assert out.index("gpu-check") < out.index("up -d --remove-orphans")
