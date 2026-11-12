"""JWT authentication for Anveshak API.

Includes:
  - Token creation with role + jti (JWT ID)
  - Token verification
  - Token authentication shared by REST and the signal WebSocket
  - Token revocation (Redis-backed blocklist)
  - JWT secret validation (startup guard)
  - Password hashing (bcrypt)
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Optional

import bcrypt as _bcrypt
import structlog
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import ExpiredSignatureError, JWTError, jwt

from ..settings import settings

_log = structlog.get_logger(__name__)


class _BcryptContext:
    """Direct bcrypt wrapper — avoids passlib 1.7 / bcrypt>=4 incompatibility."""

    def verify(self, secret: str, hashed: str) -> bool:
        return _bcrypt.checkpw(secret.encode(), hashed.encode())

    def hash(self, secret: str) -> str:
        return _bcrypt.hashpw(secret.encode(), _bcrypt.gensalt(rounds=12)).decode()


pwd_context = _BcryptContext()
bearer_scheme = HTTPBearer()


def create_access_token(
    subject: str,
    username: str = "",
    role: str = "analyst",
    org_id: Optional[str] = None,
    expires_delta: Optional[timedelta] = None,
) -> str:
    """Create a JWT with sub, username, role, org_id, jti, exp, iat."""
    expire = datetime.now(UTC) + (expires_delta or timedelta(minutes=settings.jwt_expire_minutes))
    payload = {
        "sub": subject,
        "username": username,
        "role": role,
        "org_id": org_id,
        "jti": str(uuid.uuid4()),
        "exp": expire,
        "iat": datetime.now(UTC),
    }
    return jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)


TokenRefusalReason = Literal["invalid", "expired", "revoked"]


class TokenRefusedError(Exception):
    """A token the API will not honour, and why.

    REST answers every reason with 401. The signal WebSocket closes with a
    distinct code per reason so the workbench can tell them apart.
    """

    def __init__(self, reason: TokenRefusalReason) -> None:
        super().__init__(reason)
        self.reason: TokenRefusalReason = reason


# A token without exp would never expire and one without jti could never be
# revoked, so neither is honoured. create_access_token always sets both.
_DECODE_OPTIONS = {"require_exp": True, "require_jti": True}


def decode_token(token: str) -> dict:
    """Decode and verify a JWT's signature and expiry. Raises TokenRefusedError."""
    try:
        return jwt.decode(
            token,
            settings.jwt_secret_key,
            algorithms=[settings.jwt_algorithm],
            options=_DECODE_OPTIONS,
        )
    except ExpiredSignatureError as e:
        raise TokenRefusedError("expired") from e
    except JWTError as e:
        raise TokenRefusedError("invalid") from e


def verify_token(token: str) -> dict:
    """Decode and verify a JWT. Raises 401 on invalid/expired."""
    try:
        return decode_token(token)
    except TokenRefusedError as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        ) from e


async def authenticate_token(token: str, redis: Any) -> dict:
    """The one token check REST and the signal WebSocket share.

    Verifies signature and expiry, then the Redis revocation list. Raises
    TokenRefusedError with the reason. Fails open when Redis is unavailable, see
    is_token_revoked_fail_open.
    """
    payload = decode_token(token)
    if await is_token_revoked_fail_open(redis, payload["jti"]):
        raise TokenRefusedError("revoked")
    return payload


def _get_redis_for_auth(request: Request):
    """Extract Redis pool from app state for token revocation checks."""
    return getattr(request.app.state, "arq_pool", None)


async def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
    redis=Depends(_get_redis_for_auth),
) -> dict:
    """FastAPI dependency - extract and verify current user from Bearer token."""
    try:
        return await authenticate_token(credentials.credentials, redis)
    except TokenRefusedError as e:
        detail = "Token has been revoked" if e.reason == "revoked" else "Invalid or expired token"
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=detail,
            headers={"WWW-Authenticate": "Bearer"},
        ) from e


# ---------------------------------------------------------------------------
# Token revocation (Redis-backed)
# ---------------------------------------------------------------------------


async def revoke_token(redis, jti: str, ttl_seconds: int) -> None:
    """Add a jti to the Redis blocklist with TTL matching token expiry."""
    await redis.setex(f"blocklist:{jti}", ttl_seconds, "1")


async def is_token_revoked(redis, jti: str) -> bool:
    """Check if a jti is in the Redis blocklist."""
    return bool(await redis.exists(f"blocklist:{jti}"))


async def is_token_revoked_fail_open(redis: Any, jti: str) -> bool:
    """is_token_revoked, answering False when Redis cannot be asked.

    A temporary Redis outage must not lock out every user, so the check fails
    open, and says so in the log every time it does.
    """
    if redis is None:
        _log.warning("auth.revocation_check_skipped", jti=jti, reason="no redis pool")
        return False
    try:
        return await is_token_revoked(redis, jti)
    except Exception as exc:
        _log.warning("auth.revocation_check_failed", jti=jti, error=str(exc))
        return False


# ---------------------------------------------------------------------------
# Startup guard
# ---------------------------------------------------------------------------


def validate_jwt_secret(secret: str) -> None:
    """Raise ValueError if the JWT secret is the insecure default.

    Called during API lifespan startup to prevent deployment with
    forgeable tokens.
    """
    if secret == "change-me-in-production":
        raise ValueError(
            "JWT secret is 'change-me-in-production' — "
            "set JWT_SECRET_KEY to a secure value before deployment"
        )
