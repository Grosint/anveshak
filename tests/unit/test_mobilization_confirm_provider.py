"""Model confirmation is refused on a cloud model. ADR 0009, ADR 0010.

pytest.mark.unit -- no external dependencies.
"""

from __future__ import annotations

import pytest
from anveshak.analyst import mobilization_confirm

pytestmark = pytest.mark.unit


@pytest.fixture
def confirm_enabled(monkeypatch):
    def _set(value: bool) -> None:
        monkeypatch.setattr(mobilization_confirm.settings, "mobilization_confirm_enabled", value)

    return _set


@pytest.mark.parametrize("provider", ["cloud", "refused"])
def test_confirmation_on_a_non_local_provider_stops_the_worker(confirm_enabled, provider):
    confirm_enabled(True)
    with pytest.raises(mobilization_confirm.ConfirmationRefusedError):
        mobilization_confirm.log_confirmation_startup(llm_provider=provider)


def test_confirmation_on_the_local_model_starts(confirm_enabled):
    confirm_enabled(True)
    mobilization_confirm.log_confirmation_startup(llm_provider="local")


def test_confirmation_off_starts_on_a_cloud_model(confirm_enabled):
    confirm_enabled(False)
    mobilization_confirm.log_confirmation_startup(llm_provider="cloud")
