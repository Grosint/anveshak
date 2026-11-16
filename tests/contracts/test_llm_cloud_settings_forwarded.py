"""Every cloud provider setting reaches the LLM workers.

A setting compose does not forward falls back to its code default with no
error. For ``LLM_CLOUD_EXTRA_BODY`` that default is an empty body, so a
reasoning model spends its whole budget on hidden reasoning and every label
falls back to a template, while ``.env`` looks correct.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from anveshak.llm import LLMProviderSettings

pytestmark = pytest.mark.contract

_REPO = Path(__file__).resolve().parents[2]
_COMPOSE = _REPO / "infra" / "compose.yml"

# The anchor that carries the cloud provider settings to the LLM workers.
_LLM_ENV_ANCHOR = "x-llm-env"


def _llm_env() -> dict[str, str]:
    compose = yaml.safe_load(_COMPOSE.read_text(encoding="utf-8"))
    return compose[_LLM_ENV_ANCHOR]


@pytest.mark.parametrize(
    "field",
    sorted(name for name in LLMProviderSettings.model_fields if name.startswith("llm_cloud_")),
)
def test_every_cloud_setting_is_forwarded_to_the_llm_workers(field):
    assert field.upper() in _llm_env(), (
        f"{field.upper()} is an LLMProviderSettings field but {_LLM_ENV_ANCHOR} in "
        "infra/compose.yml does not forward it, so every LLM worker runs on the code default."
    )
