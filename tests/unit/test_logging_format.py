"""LOG_FORMAT selects the renderer, independent of ENVIRONMENT.

pytest.mark.unit -- no external dependencies.

Deriving the format from ENVIRONMENT == "production" gave preprod coloured
console output that Loki cannot parse. One setting, one purpose: LOG_FORMAT
chooses the renderer, defaults to json, and refuses a value it does not know.
"""

from __future__ import annotations

import json
import logging

import pytest
import structlog
from anveshak.logging import configure_logging

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _restore_logging():
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)
    structlog.reset_defaults()


def _emit(capsys, monkeypatch, *, log_format: str | None, environment: str) -> str:
    if log_format is None:
        monkeypatch.delenv("LOG_FORMAT", raising=False)
    else:
        monkeypatch.setenv("LOG_FORMAT", log_format)
    monkeypatch.setenv("ENVIRONMENT", environment)
    configure_logging("test-service")
    structlog.get_logger("test").info("test.event", answer=42)
    return capsys.readouterr().out.strip().splitlines()[-1]


class TestRenderer:
    @pytest.mark.parametrize("environment", ["production", "preprod", "development"])
    def test_json_is_one_object_per_line_in_any_environment(self, capsys, monkeypatch, environment):
        line = _emit(capsys, monkeypatch, log_format="json", environment=environment)
        record = json.loads(line)
        assert record["event"] == "test.event"
        assert record["answer"] == 42
        assert record["service"] == "test-service"
        assert record["environment"] == environment

    def test_unset_defaults_to_json(self, capsys, monkeypatch):
        """An unset value must be production-safe."""
        line = _emit(capsys, monkeypatch, log_format=None, environment="preprod")
        assert json.loads(line)["event"] == "test.event"

    def test_console_is_not_json_even_in_production(self, capsys, monkeypatch):
        line = _emit(capsys, monkeypatch, log_format="console", environment="production")
        assert "test.event" in line
        with pytest.raises(json.JSONDecodeError):
            json.loads(line)

    def test_value_is_case_insensitive(self, capsys, monkeypatch):
        line = _emit(capsys, monkeypatch, log_format="JSON", environment="preprod")
        assert json.loads(line)["event"] == "test.event"


class TestUnknownValueIsRefused:
    @pytest.mark.parametrize("value", ["jsno", "text", "pretty"])
    def test_unknown_value_raises(self, monkeypatch, value):
        """A typo would otherwise ship unparseable logs with no error."""
        monkeypatch.setenv("LOG_FORMAT", value)
        with pytest.raises(ValueError, match="LOG_FORMAT"):
            configure_logging("test-service")
