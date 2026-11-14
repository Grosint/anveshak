"""Provider selection and the cloud guard. See ADR 0002.

The guard has one job: a development convenience must not survive silently
into a deployment. It does that with three properties.

1. ``LLM_CLOUD_ENABLED`` defaults to false, so nothing reaches a cloud
   provider unless someone set it deliberately.
2. An environment outside ``LLM_CLOUD_ALLOWED_ENVIRONMENTS`` together with
   the flag on raises rather than warns, and so does a worker starting with
   that configuration, so a misconfiguration stops a deployment instead of
   degrading into a data leak. Production is never on the allowlist; preprod
   is, on a preprod VM only (ADR 0010).
3. A half-configured cloud provider is refused too. Falling back to local on
   a missing key would be exactly the silent degradation the rest of this
   codebase spends its effort preventing.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

import httpx
import structlog
from pydantic import SecretStr
from pydantic_settings import BaseSettings

log = structlog.get_logger(__name__)

PROVIDER_LOCAL = "local"
PROVIDER_CLOUD = "cloud"
PROVIDER_REFUSED = "refused"


class CloudProviderRefusedError(RuntimeError):
    """Cloud inference was requested where it is not permitted."""


class LLMProviderSettings(BaseSettings):
    """Provider configuration. Every value is an environment variable.

    No provider name, model name, or endpoint appears in service code, which
    is architectural rule 6 applied to inference as well as to hardware.
    """

    # Matches the ENVIRONMENT variable the logging setup already reads.
    environment: str = "production"

    llm_cloud_enabled: bool = False
    llm_cloud_provider: str = ""
    llm_cloud_model: str = ""
    # SecretStr so the key does not appear in a repr of this object. A
    # structlog exception renderer, a pydantic ValidationError, or a later
    # log.error(settings=...) would otherwise print it verbatim.
    llm_cloud_api_key: SecretStr = SecretStr("")
    llm_cloud_base_url: str = ""
    llm_cloud_timeout_s: int = 120
    llm_cloud_max_tokens: int = 2048
    # Header the provider expects the key in, and any extra headers it
    # requires, as a JSON object. Both are configuration so that no provider
    # dialect is written into this module.
    llm_cloud_auth_header: str = "x-api-key"
    llm_cloud_extra_headers: str = ""

    # Environments where cloud inference is permitted at all. An allowlist,
    # never a denylist: "prod", "staging", "preprod" and "prod-dr" are all
    # environments a denylist of "production" would have let through.
    llm_cloud_allowed_environments: list[str] = ["development", "test", "local"]

    model_config = {"env_prefix": "", "case_sensitive": False, "extra": "ignore"}


def payload_hash(payload: str) -> str:
    """SHA-256 of an outbound payload.

    Logged with every cloud call so an auditor can prove what was sent without
    the audit log becoming a second copy of the data.
    """
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _environment_allowed(settings: LLMProviderSettings) -> bool:
    """True when ENVIRONMENT is on LLM_CLOUD_ALLOWED_ENVIRONMENTS."""
    environment = settings.environment.strip().lower()
    allowed = {name.strip().lower() for name in settings.llm_cloud_allowed_environments}
    return environment in allowed


def _refusal_reason(settings: LLMProviderSettings, *, check_key: bool = True) -> str | None:
    """Return why cloud access is refused, or None when it is permitted.

    Only called once the flag is on. Deny by default at every step: an
    unrecognised environment, an incomplete configuration, or a non-HTTPS
    endpoint all refuse rather than proceed.

    ``check_key=False`` skips the API key check, for a process that is
    deliberately not given the key and only reports which provider the
    deployment uses.
    """
    environment = settings.environment.strip().lower()
    if not _environment_allowed(settings):
        return (
            f"LLM_CLOUD_ENABLED is true in environment {environment!r}, which is "
            "not in LLM_CLOUD_ALLOWED_ENVIRONMENTS. Cloud inference is "
            "permitted only in development and on a preprod VM; intel data "
            "never leaves a production deployment. See ADR 0002 and ADR 0010."
        )
    if not settings.llm_cloud_provider:
        return "LLM_CLOUD_ENABLED is true but LLM_CLOUD_PROVIDER is not set"
    if not settings.llm_cloud_model:
        return "LLM_CLOUD_ENABLED is true but LLM_CLOUD_MODEL is not set"
    if check_key and not settings.llm_cloud_api_key.get_secret_value():
        return "LLM_CLOUD_ENABLED is true but LLM_CLOUD_API_KEY is not set"
    if not settings.llm_cloud_base_url:
        return "LLM_CLOUD_ENABLED is true but LLM_CLOUD_BASE_URL is not set"
    if not settings.llm_cloud_base_url.lower().startswith("https://"):
        return (
            "LLM_CLOUD_BASE_URL must be https. The API key travels in a "
            "request header, and a plaintext endpoint puts it on the wire."
        )
    headers_problem = _extra_headers_problem(settings.llm_cloud_extra_headers)
    if headers_problem is not None:
        # A provider that needs a version header rejects every call without
        # it, so a typo would fail every job one at a time. Refused instead.
        return f"LLM_CLOUD_EXTRA_HEADERS {headers_problem}"
    return None


def _extra_headers_problem(raw: str) -> str | None:
    """Why LLM_CLOUD_EXTRA_HEADERS is unusable, or None when it is fine."""
    raw = raw.strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        return f"is not valid JSON: {exc.msg}"
    if not isinstance(parsed, dict):
        return "must be a JSON object"
    return None


def resolve_provider(settings: LLMProviderSettings) -> str:
    """Return ``"local"`` or ``"cloud"``, or raise.

    Raises:
        CloudProviderRefusedError: cloud was requested in production, or
            requested with an incomplete configuration.
    """
    if not settings.llm_cloud_enabled:
        return PROVIDER_LOCAL

    reason = _refusal_reason(settings)
    if reason is not None:
        raise CloudProviderRefusedError(reason)

    return PROVIDER_CLOUD


def describe_provider(settings: LLMProviderSettings, *, check_key: bool = True) -> dict[str, Any]:
    """Describe the resolved provider for a startup log line.

    Never raises, because startup disclosure must survive a configuration that
    :func:`resolve_provider` refuses. A refused configuration is reported as
    ``provider="refused"`` with its reason.

    ``check_key=False`` is for the api, which reports the provider on
    ``/health`` and in the workbench banner but is never given the key.
    """
    if not settings.llm_cloud_enabled:
        return {
            "provider": PROVIDER_LOCAL,
            "reason": "LLM_CLOUD_ENABLED is not set, using local inference",
        }

    reason = _refusal_reason(settings, check_key=check_key)
    if reason is not None:
        return {"provider": PROVIDER_REFUSED, "reason": reason}

    return {
        "provider": PROVIDER_CLOUD,
        "reason": (
            f"LLM_CLOUD_ENABLED is set in environment {settings.environment!r}, "
            "which is on LLM_CLOUD_ALLOWED_ENVIRONMENTS"
        ),
        "cloud_provider": settings.llm_cloud_provider,
        "cloud_model": settings.llm_cloud_model,
    }


def log_provider_startup(settings: LLMProviderSettings, service: str) -> None:
    """Log which provider is in use and why, at startup, then enforce it.

    An analyst debugging a missing output at 2am needs to know why a feature
    is off, not just see no output.

    Raises:
        CloudProviderRefusedError: the configuration is refused. The reason is
            logged at ERROR first. A worker that started anyway would fail
            every LLM job one at a time, which is a degraded deployment
            rather than a stopped one.
        CloudProviderRefusedError: a cloud API key is present in an
            environment off the allowlist, even with the flag off. A live key
            in a production container is one flag away from use, and visible
            in ``docker inspect``.
    """
    description = describe_provider(settings)
    if description["provider"] == PROVIDER_REFUSED:
        log.error("llm.provider_refused", service=service, **description)
        raise CloudProviderRefusedError(description["reason"])
    if settings.llm_cloud_api_key.get_secret_value() and not _environment_allowed(settings):
        reason = (
            f"LLM_CLOUD_API_KEY is set in environment "
            f"{settings.environment.strip().lower()!r}, which is not in "
            "LLM_CLOUD_ALLOWED_ENVIRONMENTS. Remove the key from this "
            "deployment's .env. See ADR 0010."
        )
        log.error("llm.provider_refused", service=service, provider=PROVIDER_REFUSED, reason=reason)
        raise CloudProviderRefusedError(reason)
    log.info("llm.provider_selected", service=service, **description)


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------


# Hosts the local path may reach. Rule 10 is a sovereignty requirement, and
# it is only enforced if something checks: OLLAMA_HOST is an env var, so an
# unvalidated one turns "local inference" into an arbitrary outbound POST of
# collected intel, past the cloud guard entirely.
_LOCAL_HOST_SUFFIXES = ("localhost", "127.0.0.1", "::1", "ollama", ".internal", ".local")


def _assert_local_host(host: str) -> None:
    """Refuse a local-inference host that is not on the deployment boundary."""
    from urllib.parse import urlparse

    hostname = (urlparse(host).hostname or "").strip().lower()
    if not hostname:
        raise CloudProviderRefusedError(f"Local inference host is not a URL: {host!r}")
    if hostname in _LOCAL_HOST_SUFFIXES or any(
        hostname.endswith(suffix) for suffix in _LOCAL_HOST_SUFFIXES if suffix.startswith(".")
    ):
        return
    raise CloudProviderRefusedError(
        f"Local inference host {hostname!r} is not localhost or an internal "
        "Docker network name. Intel data never leaves the deployment "
        "boundary, and this path is not the guarded cloud path. See rule 10."
    )


async def _generate_local(
    prompt: str,
    *,
    model: str,
    host: str,
    timeout_s: int,
    options: dict[str, Any] | None = None,
) -> str:
    """POST to Ollama /api/generate. Rule 10: host is localhost or internal."""
    _assert_local_host(host)
    payload: dict[str, Any] = {"model": model, "prompt": prompt, "stream": False}
    if options:
        payload["options"] = options
    async with httpx.AsyncClient(timeout=float(timeout_s)) as client:
        response = await client.post(f"{host}/api/generate", json=payload)
        response.raise_for_status()
        data = response.json()
    return data.get("response", "")


async def _generate_cloud(
    prompt: str,
    settings: LLMProviderSettings,
    max_tokens: int | None = None,
) -> str:
    """POST to the configured cloud provider.

    The endpoint, the auth header name and any extra headers are all
    configuration, so no provider name, URL or dialect is written here.
    """
    digest = payload_hash(prompt)
    log.info(
        "llm.cloud_call",
        provider=settings.llm_cloud_provider,
        model=settings.llm_cloud_model,
        payload_sha256=digest,
        payload_chars=len(prompt),
    )

    # One auth header, named by configuration. Sending the key in two
    # headers doubles its exposure for no benefit.
    headers = {
        "content-type": "application/json",
        settings.llm_cloud_auth_header: settings.llm_cloud_api_key.get_secret_value(),
    }
    headers.update(_extra_headers(settings))

    body = {
        "model": settings.llm_cloud_model,
        "max_tokens": max_tokens or settings.llm_cloud_max_tokens,
        "messages": [{"role": "user", "content": prompt}],
    }
    async with httpx.AsyncClient(timeout=float(settings.llm_cloud_timeout_s)) as client:
        response = await client.post(settings.llm_cloud_base_url, json=body, headers=headers)
        response.raise_for_status()
        data = response.json()

    log.info(
        "llm.cloud_call_complete",
        provider=settings.llm_cloud_provider,
        model=settings.llm_cloud_model,
        payload_sha256=digest,
    )
    return _extract_completion(data)


def _extra_headers(settings: LLMProviderSettings) -> dict[str, str]:
    """Parse LLM_CLOUD_EXTRA_HEADERS, a JSON object, into request headers.

    A provider that needs an API version header states it here rather than
    having its dialect hardcoded in this module. A malformed value is logged
    and dropped rather than crashing the call, because the headers are
    additive and the auth header is set separately.
    """
    raw = settings.llm_cloud_extra_headers.strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        log.warning("llm.extra_headers_invalid", error=str(exc))
        return {}
    if not isinstance(parsed, dict):
        log.warning("llm.extra_headers_not_an_object")
        return {}
    return {str(k): str(v) for k, v in parsed.items()}


def _extract_completion(data: dict[str, Any]) -> str:
    """Pull the completion text out of a provider response.

    Handles the two response shapes in common use without naming a provider:
    a ``content`` block list, and an OpenAI-style ``choices`` list.
    """
    content = data.get("content")
    if isinstance(content, list):
        return "".join(block.get("text", "") for block in content if isinstance(block, dict))

    choices = data.get("choices")
    if isinstance(choices, list) and choices:
        message = choices[0].get("message") or {}
        return message.get("content", "")

    return data.get("response", "")


async def generate(
    prompt: str,
    *,
    local_model: str,
    local_host: str,
    local_timeout_s: int,
    local_options: dict[str, Any] | None = None,
    max_tokens: int | None = None,
    settings: LLMProviderSettings | None = None,
) -> str:
    """Generate a completion from the resolved provider.

    Raises:
        CloudProviderRefusedError: the configuration requests cloud inference
            where it is not permitted. Never falls back to local, because a
            silent fallback hides the misconfiguration this guard exists to
            surface.
    """
    effective = settings if settings is not None else LLMProviderSettings()
    provider = resolve_provider(effective)

    if provider == PROVIDER_CLOUD:
        # The same job must not produce a 512-token answer locally and a
        # 2048-token answer in cloud, so the caller's budget carries across.
        budget = max_tokens
        if budget is None and local_options:
            raw_budget = local_options.get("num_predict")
            budget = int(raw_budget) if isinstance(raw_budget, int) else None
        return await _generate_cloud(prompt, effective, max_tokens=budget)

    return await _generate_local(
        prompt,
        model=local_model,
        host=local_host,
        timeout_s=local_timeout_s,
        options=local_options,
    )
