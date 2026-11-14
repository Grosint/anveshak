"""Create the first super-admin on a deployment that has no account yet.

A preprod or production VM must not carry the demonstration accounts
(scripts/seed_demo_org.py refuses them outside development, test, local and
replay), and every other account is created through the API by an account
that already exists. This is the one way in on such a VM.

It runs inside the api container, which already has the database URL, the
driver and the password hasher the login route verifies against, so the VM
host needs no Python toolchain:

    make create-superadmin

The username and password are read from the terminal, never from argv or an
env var, so the password reaches neither the shell history, the process
list, nor .env. It is hashed here and never logged.

The super-admin administers the platform and reads no organisation's data
(AGENTS.md, Multi-tenancy). It carries no org_id. Organisations, their
administrators and their analysts are created by it through the API.

It creates the first super-admin only. Once any super-admin exists it
refuses, so rerunning it cannot quietly add a second platform-wide account;
further accounts are created through the API, where they are attributable.
An existing username is likewise refused rather than overwritten. Replacing
the password of an account that can create organisations is a decision an
operator makes in the database, not a side effect of rerunning a setup step.

The check and the insert run in one transaction under an advisory lock, so
two runs at once cannot both pass the check.
"""

from __future__ import annotations

import asyncio
import getpass
import re
import sys
from typing import Callable

import asyncpg
import structlog
from anveshak.db import DBConnection
from anveshak.logging import configure_logging

from .db.users import create_user
from .settings import settings

log = structlog.get_logger(__name__)

ROLE = "super-admin"

# bcrypt hashes the first 72 bytes only, and bcrypt>=4 raises rather than
# truncating. The same bounds scripts/seed_demo_org.py applies.
MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_BYTES = 72

# Login matches the username byte for byte. Whitespace or a control character
# typed by accident would create an account nobody can name at the login form.
USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9._%+@-]{3,254}$")

# A password shipped in .env.example is published, so it is not a password.
PLACEHOLDER_PREFIX = "change-me"

# Both lookups rely on this connection not being filtered by row-level
# security. It connects as the table owner, and users has no FORCE ROW LEVEL
# SECURITY, so every organisation's rows are visible. Were RLS applied, a
# username in another organisation would be invisible here and the UNIQUE
# constraint would refuse it instead, which _run reports the same way.
SQL_USERNAME_EXISTS = "SELECT 1 FROM users WHERE username = $1"
SQL_SUPERADMIN_EXISTS = "SELECT username FROM users WHERE role = 'super-admin' LIMIT 1"

# Serialises concurrent runs inside the transaction. Any fixed key works; this
# one is only ever taken here.
SQL_LOCK = "SELECT pg_advisory_xact_lock(hashtext('anveshak.create_superadmin'))"


class SuperAdminError(RuntimeError):
    """The input or the database state does not allow creating the account."""


def username_problem(username: str) -> str | None:
    """Return why this username is unusable, or None."""
    if not USERNAME_PATTERN.fullmatch(username):
        return (
            "username must be 3 to 254 characters of letters, digits and . _ % + @ -, "
            "with no spaces"
        )
    return None


def password_problem(password: str) -> str | None:
    """Return why this password is unusable, or None. Never quotes the value."""
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"password is shorter than {MIN_PASSWORD_LENGTH} characters"
    if len(password.encode()) > MAX_PASSWORD_BYTES:
        return f"password is longer than {MAX_PASSWORD_BYTES} bytes, which bcrypt cannot hash"
    if password.lower().startswith(PLACEHOLDER_PREFIX):
        return f"password starts with {PLACEHOLDER_PREFIX!r}, the published placeholder"
    if password != password.strip():
        return "password starts or ends with whitespace"
    return None


def read_credentials(
    read_line: Callable[[str], str] = input,
    read_secret: Callable[[str], str] = getpass.getpass,
) -> tuple[str, str]:
    """Prompt for the username and the password twice. Raise on bad input."""
    username = read_line("Super-admin username: ").strip()
    problem = username_problem(username)
    if problem:
        raise SuperAdminError(problem)

    password = read_secret("Password: ")
    problem = password_problem(password)
    if problem:
        raise SuperAdminError(problem)
    if read_secret("Repeat password: ") != password:
        raise SuperAdminError("the two passwords differ")
    return username, password


async def create_superadmin(conn: DBConnection, username: str, password: str) -> str:
    """Insert the first super-admin and return its id.

    The caller holds a transaction, so the lock and both checks cover the
    insert. Refuses when any super-admin exists, or when the username is taken.
    """
    await conn.execute(SQL_LOCK)
    existing = await conn.fetchval(SQL_SUPERADMIN_EXISTS)
    if existing:
        raise SuperAdminError(
            f"a super-admin already exists ({existing!r}); nothing was changed. "
            "Create further accounts through the workbench"
        )
    if await conn.fetchval(SQL_USERNAME_EXISTS, username):
        raise SuperAdminError(
            f"user {username!r} already exists; nothing was changed. "
            "Choose another username, or change that account deliberately in the database"
        )
    return await create_user(conn, username, password, role=ROLE, org_id=None)


async def _create(username: str, password: str) -> str:
    conn = await asyncpg.connect(settings.postgres_url.replace("+asyncpg", ""))
    try:
        async with conn.transaction():
            return await create_superadmin(conn, username, password)
    except asyncpg.UniqueViolationError as exc:
        # Only reachable if the check missed a row, for example under RLS.
        raise SuperAdminError(f"user {username!r} already exists; nothing was changed") from exc
    finally:
        await conn.close()


async def _run() -> int:
    if not sys.stdin.isatty():
        # getpass falls back to echoing the password when there is no
        # terminal. `docker compose exec -T` would do exactly that.
        print("error: run interactively: make create-superadmin", file=sys.stderr)
        return 2
    try:
        username, password = read_credentials()
    except SuperAdminError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        print("\nerror: cancelled; nothing was changed", file=sys.stderr)
        return 1

    try:
        user_id = await _create(username, password)
    except SuperAdminError as exc:
        log.warning("superadmin.refused", username=username, reason=str(exc))
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - report the class only, never the locals
        # The traceback would carry the frame that holds the password if a
        # locals-printing traceback hook were ever installed in the image.
        log.error("superadmin.failed", username=username, error=type(exc).__name__)
        print(f"error: {type(exc).__name__}; nothing was changed", file=sys.stderr)
        return 1

    log.info("superadmin.created", username=username, user_id=user_id)
    print(f"Created super-admin {username!r}. Log in and create the first organisation.")
    return 0


def main() -> int:
    """Entry point for `python -m anveshak.api.create_superadmin`."""
    configure_logging("api")
    return asyncio.run(_run())


if __name__ == "__main__":
    raise SystemExit(main())
