"""Which kind of deployment this is, for /health and the workbench banner.

Preprod is production in every respect except that LLM calls go to a cloud
model (ADR 0010). Nobody should demonstrate a preprod VM to a client without
seeing that, so the api reports the environment and the resolved provider,
and the workbench shows a banner whenever the environment is not production.

The api is never given LLM_CLOUD_API_KEY, so the provider is resolved without
the key check. The workers resolve it with the key, and refuse to start on a
configuration the guard refuses.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from anveshak.llm import LLMProviderSettings, describe_provider
from pydantic import BaseModel, ConfigDict

ProviderName = Literal["local", "cloud", "refused"]


class DeploymentInfo(BaseModel):
    """The environment name and the LLM provider it resolves to.

    Carries no key, endpoint or model name. Served without authentication so
    the login page can show the banner too.
    """

    model_config = ConfigDict(strict=True, frozen=True)

    environment: str
    llm_provider: ProviderName


@lru_cache(maxsize=1)
def deployment_info() -> DeploymentInfo:
    """Resolve once per process. Both values come from the environment at start."""
    settings = LLMProviderSettings()
    description = describe_provider(settings, check_key=False)
    return DeploymentInfo(
        environment=settings.environment.strip().lower(),
        llm_provider=description["provider"],
    )


def provider_reason() -> str:
    """Why the provider resolved as it did, for the startup log."""
    return str(describe_provider(LLMProviderSettings(), check_key=False)["reason"])
