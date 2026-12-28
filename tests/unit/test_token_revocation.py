"""Unit tests for token revocation enforcement.

Critical fix: is_token_revoked() exists but was never called in the auth
pipeline. After logout, revoked tokens must be rejected with 401.

Issue #87: REST and the signal WebSocket share one check, authenticate_token,
so the reasons it refuses a token are pinned here.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from anveshak.api.auth.jwt import (
    TokenRefusedError,
    authenticate_token,
    create_access_token,
    get_current_user,
    is_token_revoked,
    is_token_revoked_fail_open,
)
from anveshak.api.settings import settings
from fastapi import HTTPException
from jose import jwt

pytestmark = pytest.mark.unit


def _token(**kwargs) -> str:
    return create_access_token(subject="user-1", username="analyst", org_id="org-1", **kwargs)


def _creds(token: str) -> MagicMock:
    creds = MagicMock()
    creds.credentials = token
    return creds


def _redis(*, revoked: bool) -> AsyncMock:
    redis = AsyncMock()
    redis.exists = AsyncMock(return_value=1 if revoked else 0)
    return redis


class TestTokenRevocationEnforcement:
    """get_current_user must reject revoked tokens."""

    @pytest.mark.asyncio
    async def test_revoked_token_raises_401(self):
        """After revoke_token(), subsequent requests with that jti get 401."""
        with pytest.raises(HTTPException) as exc_info:
            await get_current_user(credentials=_creds(_token()), redis=_redis(revoked=True))

        assert exc_info.value.status_code == 401
        assert "revoked" in exc_info.value.detail.lower()

    @pytest.mark.asyncio
    async def test_non_revoked_token_passes(self):
        """Valid, non-revoked token should return user payload normally."""
        token = _token()
        result = await get_current_user(credentials=_creds(token), redis=_redis(revoked=False))

        assert result["sub"] == "user-1"
        assert result["jti"] == jwt.get_unverified_claims(token)["jti"]

    @pytest.mark.asyncio
    async def test_revocation_check_uses_blocklist_key(self):
        """is_token_revoked must check blocklist:{jti} key in Redis."""
        mock_redis = _redis(revoked=True)

        assert await is_token_revoked(mock_redis, "test-jti-123") is True
        mock_redis.exists.assert_called_once_with("blocklist:test-jti-123")

    @pytest.mark.asyncio
    async def test_redis_unavailable_allows_request(self):
        """If Redis is down, fail open — don't block all requests."""
        mock_redis = AsyncMock()
        mock_redis.exists = AsyncMock(side_effect=Exception("Redis connection lost"))

        result = await get_current_user(credentials=_creds(_token()), redis=mock_redis)
        assert result["sub"] == "user-1"

    @pytest.mark.asyncio
    async def test_expired_token_raises_401(self):
        with pytest.raises(HTTPException) as exc_info:
            await get_current_user(
                credentials=_creds(_token(expires_delta=timedelta(seconds=-1))),
                redis=_redis(revoked=False),
            )
        assert exc_info.value.status_code == 401


class TestAuthenticateToken:
    """The shared check names why it refused, so the WebSocket can say so."""

    @pytest.mark.asyncio
    async def test_valid_token_returns_payload(self):
        payload = await authenticate_token(_token(), _redis(revoked=False))
        assert payload["org_id"] == "org-1"

    @pytest.mark.asyncio
    async def test_revoked(self):
        with pytest.raises(TokenRefusedError) as exc_info:
            await authenticate_token(_token(), _redis(revoked=True))
        assert exc_info.value.reason == "revoked"

    @pytest.mark.asyncio
    async def test_expired(self):
        with pytest.raises(TokenRefusedError) as exc_info:
            await authenticate_token(
                _token(expires_delta=timedelta(seconds=-1)), _redis(revoked=False)
            )
        assert exc_info.value.reason == "expired"

    @pytest.mark.asyncio
    async def test_bad_signature_is_invalid(self):
        forged = jwt.encode(
            jwt.get_unverified_claims(_token()), "not-the-secret", algorithm=settings.jwt_algorithm
        )
        with pytest.raises(TokenRefusedError) as exc_info:
            await authenticate_token(forged, _redis(revoked=False))
        assert exc_info.value.reason == "invalid"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("claim", ["exp", "jti"])
    async def test_token_missing_exp_or_jti_is_invalid(self, claim: str):
        """No exp never expires and no jti can never be revoked: both refused."""
        claims = jwt.get_unverified_claims(_token())
        del claims[claim]
        token = jwt.encode(claims, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)

        with pytest.raises(TokenRefusedError) as exc_info:
            await authenticate_token(token, _redis(revoked=False))
        assert exc_info.value.reason == "invalid"

    @pytest.mark.asyncio
    async def test_no_redis_fails_open(self):
        payload = await authenticate_token(_token(), None)
        assert payload["sub"] == "user-1"


class TestRevocationFailOpen:
    @pytest.mark.asyncio
    async def test_redis_error_answers_not_revoked(self):
        redis = AsyncMock()
        redis.exists = AsyncMock(side_effect=ConnectionError("down"))
        assert await is_token_revoked_fail_open(redis, "jti-1") is False

    @pytest.mark.asyncio
    async def test_no_redis_answers_not_revoked(self):
        assert await is_token_revoked_fail_open(None, "jti-1") is False

    @pytest.mark.asyncio
    async def test_revoked_answers_true(self):
        assert await is_token_revoked_fail_open(_redis(revoked=True), "jti-1") is True
