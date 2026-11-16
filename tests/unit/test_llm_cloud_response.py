"""What the provider sends to a cloud model, and what it makes of the answer.

A reasoning model spent the whole ``max_tokens`` budget on hidden reasoning
and returned no text. The provider kept only the text blocks, so every caller
saw an empty string and logged a "parse error" for what was a truncated
answer. These tests pin two fixes at the ``generate`` seam: request-body
options come from configuration, and a truncated answer raises its own error.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from anveshak.llm import (
    CloudProviderRefusedError,
    LLMOutputTruncatedError,
    LLMProviderSettings,
    generate,
)
from anveshak.llm import provider as provider_module
from structlog.testing import capture_logs

pytestmark = pytest.mark.unit

# The live response recorded from claude-haiku-5-5 with reasoning on and a
# 512-token budget: HTTP 200, one empty thinking block, no text.
TRUNCATED_BY_REASONING: dict[str, Any] = {
    "id": "msg_recorded",
    "type": "message",
    "role": "assistant",
    "model": "claude-haiku-5-5",
    "content": [{"type": "thinking", "thinking": "", "signature": "sig"}],
    "stop_reason": "max_tokens",
    "usage": {"input_tokens": 1830, "output_tokens": 512, "thinking_tokens": 512},
}

COMPLETE_ANSWER: dict[str, Any] = {
    "id": "msg_ok",
    "type": "message",
    "role": "assistant",
    "content": [{"type": "text", "text": '{"label": "Border shelling in Poonch"}'}],
    "stop_reason": "end_turn",
    "usage": {"input_tokens": 1830, "output_tokens": 178},
}


def _cloud_settings(**overrides: Any) -> LLMProviderSettings:
    base: dict[str, Any] = {
        "environment": "development",
        "llm_cloud_enabled": True,
        "llm_cloud_provider": "someprovider",
        "llm_cloud_model": "somemodel",
        "llm_cloud_api_key": "key",
        "llm_cloud_base_url": "https://provider.example/v1/messages",
    }
    base.update(overrides)
    return LLMProviderSettings(**base)


class _Recorder:
    """Answers every request with one response and keeps the request bodies."""

    def __init__(self, response: dict[str, Any]) -> None:
        self.response = response
        self.bodies: list[dict[str, Any]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.bodies.append(json.loads(request.content))
        return httpx.Response(200, json=self.response)


@pytest.fixture
def answer_with(monkeypatch: pytest.MonkeyPatch):
    """Route the provider's HTTP client through a MockTransport."""

    real_client = httpx.AsyncClient

    def install(response: dict[str, Any]) -> _Recorder:
        recorder = _Recorder(response)

        def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(recorder.handler)
            return real_client(*args, **kwargs)

        monkeypatch.setattr(provider_module.httpx, "AsyncClient", client)
        return recorder

    return install


async def _generate(settings: LLMProviderSettings, max_tokens: int = 512) -> str:
    return await generate(
        "prompt",
        local_model="unused",
        local_host="http://localhost:11434",
        local_timeout_s=5,
        max_tokens=max_tokens,
        settings=settings,
    )


class TestExtraBodyComesFromConfiguration:
    async def test_the_extra_body_is_merged_and_the_callers_budget_is_kept(self, answer_with):
        recorder = answer_with(COMPLETE_ANSWER)
        settings = _cloud_settings(llm_cloud_extra_body='{"thinking": {"type": "disabled"}}')

        await _generate(settings, max_tokens=512)

        body = recorder.bodies[0]
        assert body["thinking"] == {"type": "disabled"}
        assert body["max_tokens"] == 512
        assert body["model"] == "somemodel"
        assert body["messages"] == [{"role": "user", "content": "prompt"}]

    async def test_a_reserved_key_is_refused_before_any_call(self, answer_with):
        """The model, budget and prompt belong to the caller, and a streamed
        answer is one this module cannot parse."""
        recorder = answer_with(COMPLETE_ANSWER)
        settings = _cloud_settings(
            llm_cloud_extra_body='{"max_tokens": 99999, "thinking": {"type": "disabled"}}'
        )

        with pytest.raises(CloudProviderRefusedError, match="reserved keys \\['max_tokens'\\]"):
            await _generate(settings)

        assert recorder.bodies == []

    async def test_a_reserved_key_that_reaches_a_call_is_dropped_and_logged(self, answer_with):
        """Second line, for a caller that reached the call without the guard."""
        recorder = answer_with(COMPLETE_ANSWER)
        settings = _cloud_settings(
            llm_cloud_extra_body=(
                '{"max_tokens": 99999, "model": "other", "messages": [], '
                '"stream": true, "thinking": {"type": "disabled"}}'
            )
        )

        with capture_logs() as logs:
            await provider_module._generate_cloud("prompt", settings, max_tokens=512)

        body = recorder.bodies[0]
        assert body["max_tokens"] == 512
        assert body["model"] == "somemodel"
        assert body["messages"] == [{"role": "user", "content": "prompt"}]
        assert "stream" not in body
        assert body["thinking"] == {"type": "disabled"}
        reserved = [e for e in logs if e["event"] == "llm.extra_body_reserved_key"]
        assert sorted(e["key"] for e in reserved) == ["max_tokens", "messages", "model", "stream"]

    @pytest.mark.parametrize("raw", ["", "   "])
    async def test_an_empty_extra_body_leaves_the_body_unchanged(self, answer_with, raw):
        recorder = answer_with(COMPLETE_ANSWER)

        await _generate(_cloud_settings(llm_cloud_extra_body=raw), max_tokens=512)

        assert set(recorder.bodies[0]) == {"model", "max_tokens", "messages"}

    @pytest.mark.parametrize("raw", ["not json", '["a"]', '{"thinking":'])
    async def test_an_unusable_extra_body_is_refused_before_any_call(self, answer_with, raw):
        """A typo in the option that turns reasoning off would truncate every
        answer one job at a time, so it stops the worker instead, the same as
        an unusable LLM_CLOUD_EXTRA_HEADERS."""
        recorder = answer_with(COMPLETE_ANSWER)

        with pytest.raises(CloudProviderRefusedError, match="LLM_CLOUD_EXTRA_BODY"):
            await _generate(_cloud_settings(llm_cloud_extra_body=raw))

        assert recorder.bodies == []


class TestTruncationIsItsOwnError:
    async def test_an_answer_cut_off_by_reasoning_raises_truncated(self, answer_with):
        answer_with(TRUNCATED_BY_REASONING)

        with capture_logs() as logs, pytest.raises(LLMOutputTruncatedError):
            await _generate(_cloud_settings())

        complete = next(e for e in logs if e["event"] == "llm.cloud_call_complete")
        assert complete["stop_reason"] == "max_tokens"
        assert complete["output_tokens"] == 512
        assert complete["thinking_tokens"] == 512

    async def test_an_openai_shaped_length_stop_raises_truncated(self, answer_with):
        answer_with(
            {
                "choices": [{"message": {"content": '{"label": "Bord'}, "finish_reason": "length"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 512},
            }
        )

        with pytest.raises(LLMOutputTruncatedError):
            await _generate(_cloud_settings())

    async def test_truncated_is_a_value_error_so_existing_callers_still_catch_it(self, answer_with):
        answer_with(TRUNCATED_BY_REASONING)

        with pytest.raises(ValueError):
            await _generate(_cloud_settings())

    async def test_a_complete_answer_returns_its_text_and_logs_the_stop_reason(self, answer_with):
        answer_with(COMPLETE_ANSWER)

        with capture_logs() as logs:
            text = await _generate(_cloud_settings())

        assert text == '{"label": "Border shelling in Poonch"}'
        complete = next(e for e in logs if e["event"] == "llm.cloud_call_complete")
        assert complete["stop_reason"] == "end_turn"
        assert complete["output_tokens"] == 178
        # Not reported is not zero.
        assert complete["thinking_tokens"] is None

    async def test_an_openai_shaped_reasoning_count_is_read(self, answer_with):
        answer_with(
            {
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 40,
                    "completion_tokens_details": {"reasoning_tokens": 25},
                },
            }
        )

        with capture_logs() as logs:
            await _generate(_cloud_settings())

        complete = next(e for e in logs if e["event"] == "llm.cloud_call_complete")
        assert complete["input_tokens"] == 10
        assert complete["output_tokens"] == 40
        assert complete["thinking_tokens"] == 25


class TestLocalTruncation:
    async def test_an_ollama_length_stop_raises_truncated(self, answer_with):
        answer_with({"response": '{"label": "Bord', "done": True, "done_reason": "length"})

        with pytest.raises(LLMOutputTruncatedError):
            await _generate(LLMProviderSettings(llm_cloud_enabled=False))

    async def test_an_ollama_stop_returns_the_text(self, answer_with):
        answer_with({"response": '{"label": "x"}', "done": True, "done_reason": "stop"})

        assert await _generate(LLMProviderSettings(llm_cloud_enabled=False)) == '{"label": "x"}'
