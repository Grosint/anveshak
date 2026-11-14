"""The api reports which kind of deployment it is. ADR 0010.

pytest.mark.unit -- no DB, no Redis, no Ollama.

Preprod sends LLM calls to a cloud model. /health and /api/v1/deployment
report the environment and the resolved provider so an operator and the
workbench banner can tell preprod from production, and the api skips the
Ollama warm-up when inference is not local.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

pytestmark = pytest.mark.unit

CLOUD_ENV = {
    "ENVIRONMENT": "preprod",
    "LLM_CLOUD_ENABLED": "true",
    "LLM_CLOUD_PROVIDER": "anthropic",
    "LLM_CLOUD_MODEL": "claude-haiku-5-5",
    "LLM_CLOUD_BASE_URL": "https://provider.example/v1/messages",
    "LLM_CLOUD_ALLOWED_ENVIRONMENTS": '["preprod"]',
}


@pytest.fixture
def env(monkeypatch):
    """Clear the provider env, and the per-process cache, around each test."""
    from anveshak.api import deployment

    for key in (*CLOUD_ENV, "LLM_CLOUD_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    deployment.deployment_info.cache_clear()

    def _apply(values: dict[str, str]) -> None:
        for key, value in values.items():
            monkeypatch.setenv(key, value)
        deployment.deployment_info.cache_clear()

    yield _apply
    deployment.deployment_info.cache_clear()


def _client() -> TestClient:
    from anveshak.api.routes.health import router

    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


class TestDeploymentInfo:
    def test_production_with_local_inference(self, env):
        env({"ENVIRONMENT": "production"})
        from anveshak.api.deployment import deployment_info

        info = deployment_info()
        assert info.environment == "production"
        assert info.llm_provider == "local"

    def test_preprod_reports_cloud_without_the_key(self, env):
        """The api is never given LLM_CLOUD_API_KEY and must still say cloud."""
        env(CLOUD_ENV)
        from anveshak.api.deployment import deployment_info

        assert deployment_info().llm_provider == "cloud"

    def test_production_with_the_flag_forced_reports_refused(self, env):
        env(CLOUD_ENV | {"ENVIRONMENT": "production"})
        from anveshak.api.deployment import deployment_info

        assert deployment_info().llm_provider == "refused"

    def test_environment_is_normalised(self, env):
        env({"ENVIRONMENT": " PreProd "})
        from anveshak.api.deployment import deployment_info

        assert deployment_info().environment == "preprod"


class TestRoutes:
    def test_health_carries_environment_and_provider(self, env):
        env(CLOUD_ENV)
        body = _client().get("/health").json()
        assert body["status"] == "ok"
        assert body["environment"] == "preprod"
        assert body["llm_provider"] == "cloud"

    def test_deployment_route_is_unauthenticated(self, env):
        """The login page shows the banner too."""
        env(CLOUD_ENV)
        response = _client().get("/api/v1/deployment")
        assert response.status_code == 200
        assert response.json() == {"environment": "preprod", "llm_provider": "cloud"}

    def test_deployment_route_carries_no_model_or_endpoint(self, env):
        env(CLOUD_ENV)
        text = _client().get("/api/v1/deployment").text
        assert "claude" not in text
        assert "provider.example" not in text

    def test_deployment_route_is_registered_in_main(self):
        from anveshak.api.main import app

        paths = {route.path for route in app.routes if hasattr(route, "path")}
        assert "/api/v1/deployment" in paths


class TestOllamaWarmup:
    async def _run_lifespan(self, monkeypatch) -> AsyncMock:
        from anveshak.api import main

        warm = AsyncMock()
        monkeypatch.setattr(main, "_warm_ollama", warm)
        monkeypatch.setattr(main, "create_pool", AsyncMock())
        monkeypatch.setattr(main, "close_pool", AsyncMock())
        monkeypatch.setattr(main, "arq_create_pool", AsyncMock())
        monkeypatch.setattr(main, "signal_delivery_loop", AsyncMock())
        app = FastAPI()
        async with main.lifespan(app):
            pass
        return warm

    @pytest.mark.asyncio
    async def test_warmup_is_skipped_on_cloud_inference(self, env, monkeypatch):
        env(CLOUD_ENV)
        warm = await self._run_lifespan(monkeypatch)
        warm.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_warmup_runs_on_local_inference(self, env, monkeypatch):
        env({"ENVIRONMENT": "production"})
        warm = await self._run_lifespan(monkeypatch)
        warm.assert_awaited_once()
