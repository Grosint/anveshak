"""Deployment profiles: preprod is production except for a cloud model.

pytest.mark.unit -- reads files only, no external dependencies.

`infra/env/production.env` and `infra/env/preprod.env` are layered over the
per-VM `.env` by `make up-prod DEPLOY_ENV=...`. The difference between the two
is the whole of what makes preprod not production, so it is pinned here as an
invariant rather than left to be remembered. See ADR 0010.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest
from anveshak.llm import (
    CloudProviderRefusedError,
    LLMProviderSettings,
    resolve_provider,
)
from dotenv import dotenv_values

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
PROFILE_DIR = REPO_ROOT / "infra" / "env"
PRODUCTION = PROFILE_DIR / "production.env"
PREPROD = PROFILE_DIR / "preprod.env"
ENV_EXAMPLE = REPO_ROOT / ".env.example"
VERIFIER = REPO_ROOT / "scripts" / "verify_env_forwarding.py"

# The keys on which preprod may differ from production, and nothing else.
# Adding a key here is a decision to make preprod less like production, so it
# belongs in the same review as an amendment to ADR 0010.
ALLOWED_DIFFERENCES = frozenset(
    {
        "ENVIRONMENT",
        "LLM_CLOUD_ENABLED",
        "LLM_CLOUD_PROVIDER",
        "LLM_CLOUD_MODEL",
        "LLM_CLOUD_BASE_URL",
        "LLM_CLOUD_AUTH_HEADER",
        "LLM_CLOUD_EXTRA_HEADERS",
        "LLM_CLOUD_EXTRA_BODY",
        "LLM_CLOUD_ALLOWED_ENVIRONMENTS",
        "MOBILIZATION_CONFIRM_ENABLED",
        "ANVESHAK_DOMAIN",
        "API_ALLOWED_ORIGINS",
    }
)

SECRET_MARKERS = ("API_KEY", "PASSWORD", "SECRET", "TOKEN", "SESSION_STRING")


def _profile(path: Path) -> dict[str, str]:
    values = dotenv_values(path)
    return {key: value or "" for key, value in values.items()}


def _provider_settings(profile: dict[str, str], monkeypatch, **extra: str):
    """Build provider settings the way a container does: from the environment."""
    for key in list(LLMProviderSettings.model_fields):
        monkeypatch.delenv(key.upper(), raising=False)
    for key, value in {**profile, **extra}.items():
        monkeypatch.setenv(key, value)
    return LLMProviderSettings()


def _load_verifier():
    spec = importlib.util.spec_from_file_location("verify_env_forwarding", VERIFIER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["verify_env_forwarding"] = module
    spec.loader.exec_module(module)
    return module


class TestProviderResolution:
    def test_production_resolves_to_local(self, monkeypatch):
        settings = _provider_settings(_profile(PRODUCTION), monkeypatch)
        assert resolve_provider(settings) == "local"

    def test_production_refuses_cloud_even_if_the_flag_is_forced(self, monkeypatch):
        """A key copied into a production .env must not open the cloud path."""
        profile = _profile(PREPROD) | {"ENVIRONMENT": _profile(PRODUCTION)["ENVIRONMENT"]}
        profile["LLM_CLOUD_ALLOWED_ENVIRONMENTS"] = _profile(PRODUCTION)[
            "LLM_CLOUD_ALLOWED_ENVIRONMENTS"
        ]
        settings = _provider_settings(profile, monkeypatch, LLM_CLOUD_API_KEY="dummy")
        with pytest.raises(CloudProviderRefusedError):
            resolve_provider(settings)

    def test_preprod_resolves_to_cloud_with_a_key(self, monkeypatch):
        settings = _provider_settings(_profile(PREPROD), monkeypatch, LLM_CLOUD_API_KEY="dummy")
        assert resolve_provider(settings) == "cloud"

    def test_preprod_without_a_key_is_refused_not_downgraded(self, monkeypatch):
        settings = _provider_settings(_profile(PREPROD), monkeypatch, LLM_CLOUD_API_KEY="")
        with pytest.raises(CloudProviderRefusedError):
            resolve_provider(settings)

    def test_the_production_environment_is_not_on_its_own_cloud_allowlist(self):
        production = _profile(PRODUCTION)
        allowed = json.loads(production["LLM_CLOUD_ALLOWED_ENVIRONMENTS"])
        assert production["ENVIRONMENT"] not in allowed

    def test_preprod_allows_only_itself(self):
        preprod = _profile(PREPROD)
        assert json.loads(preprod["LLM_CLOUD_ALLOWED_ENVIRONMENTS"]) == ["preprod"]


class TestPreprodIsProductionExceptTheAllowlist:
    def test_both_profiles_set_the_same_keys(self):
        assert set(_profile(PRODUCTION)) == set(_profile(PREPROD))

    def test_values_differ_only_on_the_allowlist(self):
        production, preprod = _profile(PRODUCTION), _profile(PREPROD)
        differing = {key for key in production if production[key] != preprod[key]}
        unexpected = differing - ALLOWED_DIFFERENCES
        assert not unexpected, (
            f"preprod differs from production on {sorted(unexpected)}. Either make "
            "them equal, or add the key to ALLOWED_DIFFERENCES and amend ADR 0010."
        )

    def test_both_log_json_for_loki(self):
        assert _profile(PRODUCTION)["LOG_FORMAT"] == "json"
        assert _profile(PREPROD)["LOG_FORMAT"] == "json"

    def test_mobilization_confirmation_is_off_in_preprod(self):
        """A precision measured against a cloud model says nothing about prod. ADR 0009."""
        assert _profile(PREPROD)["MOBILIZATION_CONFIRM_ENABLED"] == "false"

    def test_replay_only_and_bridge_flags_are_off_in_both(self):
        for profile in (_profile(PRODUCTION), _profile(PREPROD)):
            assert profile["VIRTUAL_CLOCK_ENABLED"] == "false"
            assert profile["ANVESHAK_DRISHTI_BRIDGE"] == "false"

    def test_allowed_origins_follow_the_domain(self):
        for profile in (_profile(PRODUCTION), _profile(PREPROD)):
            assert profile["API_ALLOWED_ORIGINS"] == f"https://{profile['ANVESHAK_DOMAIN']}"


class TestProfilesHoldNoSecrets:
    @pytest.mark.parametrize("path", [PRODUCTION, PREPROD], ids=lambda p: p.name)
    def test_no_secret_bearing_key(self, path):
        secret_keys = [
            key for key in _profile(path) if any(marker in key for marker in SECRET_MARKERS)
        ]
        assert not secret_keys, f"{path.name} is committed; move {secret_keys} to the VM .env"


class TestProfileKeysReachAContainer:
    """A profile key that compose never forwards is a silently ignored setting."""

    @pytest.mark.parametrize("path", [PRODUCTION, PREPROD], ids=lambda p: p.name)
    def test_every_key_is_documented_in_env_example(self, path):
        documented = set(dotenv_values(ENV_EXAMPLE))
        missing = set(_profile(path)) - documented
        assert not missing, f"{path.name} sets keys .env.example does not document: {missing}"

    @pytest.mark.parametrize("path", [PRODUCTION, PREPROD], ids=lambda p: p.name)
    def test_every_key_is_forwarded_by_compose(self, path):
        verifier = _load_verifier()
        forwarded = verifier.compose_vars() | set(verifier.EXEMPT_VARS)
        unforwarded = set(_profile(path)) - forwarded
        assert not unforwarded, f"{path.name} sets keys compose never forwards: {unforwarded}"

    def test_the_verifier_checks_profiles_too(self):
        """`make verify-env` and this test must not drift apart."""
        verifier = _load_verifier()
        assert verifier.profile_problems() == []


def _make(*args: str) -> str:
    """Run make in dry mode against the real Makefile. No docker is touched."""
    import shutil
    import subprocess

    if shutil.which("make") is None:
        pytest.skip("make is not installed")
    result = subprocess.run(
        ["make", "-s", "--no-print-directory", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout + result.stderr


class TestMakefileLayersTheProfile:
    """deploy.sh and every manual make target share one compose command."""

    @pytest.mark.parametrize("name", ["preprod", "production"])
    def test_profile_is_layered_after_env_with_the_prod_overlay(self, name):
        command = _make("print-compose", f"DEPLOY_ENV={name}", "ANVESHAK_GPU=false")
        assert f"--env-file .env --env-file infra/env/{name}.env" in command
        assert "-f infra/compose.yml -f infra/compose.prod.yml" in command

    def test_development_reads_env_alone(self):
        command = _make("print-compose", "DEPLOY_ENV=")
        assert "infra/env/" not in command
        assert "compose.prod.yml" not in command

    def test_an_unknown_profile_stops_make(self):
        assert "is not a deployment profile" in _make(
            "print-compose", "DEPLOY_ENV=staging", "ANVESHAK_GPU=false"
        )

    def test_a_path_is_not_a_profile(self):
        assert "is not a deployment profile" in _make(
            "print-compose", "DEPLOY_ENV=../env/preprod", "ANVESHAK_GPU=false"
        )

    def test_up_prod_refuses_an_empty_profile(self):
        assert "DEPLOY_ENV is not set" in _make("up-prod", "DEPLOY_ENV=")

    def test_host_scripts_see_the_profile(self):
        recipe = _make("-n", "demo-detect", "DEPLOY_ENV=preprod", "ANVESHAK_GPU=false")
        assert ". ./.env; . ./infra/env/preprod.env;" in recipe


class TestGrafanaCanSeparateEnvironments:
    """The Prometheus external label is what separates preprod from production."""

    def test_external_label_uses_a_form_prometheus_expands(self):
        """Prometheus expands ${VAR} but renders ${VAR:-default} as an empty label."""
        import yaml

        config = yaml.safe_load(
            (REPO_ROOT / "infra" / "configs" / "prometheus" / "prometheus.yml").read_text()
        )
        assert config["global"]["external_labels"]["environment"] == "${ENVIRONMENT}"

    def test_prometheus_container_receives_environment(self):
        import yaml

        compose = yaml.safe_load((REPO_ROOT / "infra" / "compose.yml").read_text())
        environment = compose["services"]["prometheus"]["environment"]
        assert environment["ENVIRONMENT"] == "${ENVIRONMENT:-production}"


class TestTheApiNeverHoldsTheKey:
    def test_api_gets_the_keyless_provider_settings_only(self):
        import yaml

        compose = yaml.safe_load((REPO_ROOT / "infra" / "compose.yml").read_text())
        api = compose["services"]["api"]["environment"]
        assert "LLM_CLOUD_ENABLED" in api
        assert "LLM_CLOUD_API_KEY" not in api
        for worker in ("analyse-worker", "report-worker"):
            assert "LLM_CLOUD_API_KEY" in compose["services"][worker]["environment"]


class TestProfilesAreCommitted:
    """A gitignored profile exists on the laptop that wrote it and nowhere else."""

    @pytest.mark.parametrize("path", [PRODUCTION, PREPROD], ids=lambda p: p.name)
    def test_profile_is_not_gitignored(self, path):
        import shutil
        import subprocess

        if shutil.which("git") is None or not (REPO_ROOT / ".git").exists():
            pytest.skip("not a git checkout")
        result = subprocess.run(
            ["git", "check-ignore", "-q", str(path.relative_to(REPO_ROOT))],
            cwd=REPO_ROOT,
            check=False,
        )
        assert result.returncode == 1, f"{path.name} is gitignored, so a VM never receives it"

    def test_the_verifier_refuses_a_missing_profile(self, monkeypatch, tmp_path):
        verifier = _load_verifier()
        monkeypatch.setattr(verifier, "PROFILE_DIR", tmp_path)
        problems = verifier.profile_problems()
        assert any("preprod.env is missing" in line for line in problems)
        assert any("production.env is missing" in line for line in problems)
