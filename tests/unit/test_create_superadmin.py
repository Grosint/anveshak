"""The first super-admin on a VM where demonstration accounts are refused.

pytest.mark.unit -- mock DB and mock terminal, no external dependencies.
"""

from __future__ import annotations

import io
from collections.abc import Callable
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import bcrypt
import pytest
from anveshak.api import create_superadmin as cli
from anveshak.api.db import users as users_db

pytestmark = pytest.mark.unit

GOOD_PASSWORD = "correct-horse-battery-staple"


def _repo_root() -> Path:
    for path in Path(__file__).resolve().parents:
        if (path / "uv.lock").is_file() and (path / "Makefile").is_file():
            return path
    raise RuntimeError("repository root not found above this test")


def _prompts(username: str, *secrets: str) -> tuple[Callable[[str], str], Callable[[str], str]]:
    """A fake terminal: one line for the username, then each secret in turn."""
    answers = iter(secrets)
    return (lambda _prompt: username), (lambda _prompt: next(answers))


def _conn(*, superadmin: str | None = None, username_taken: bool = False) -> AsyncMock:
    conn = AsyncMock()
    # fetchval in order: any super-admin, this username, INSERT ... RETURNING id.
    conn.fetchval = AsyncMock(
        side_effect=[superadmin, 1 if username_taken else None, "new-user-id"]
    )
    return conn


class TestUsername:
    @pytest.mark.parametrize("name", ["ops@grosint.in", "root.admin", "a_b-c+d@x.io"])
    def test_accepts_a_plain_username(self, name: str) -> None:
        assert cli.username_problem(name) is None

    @pytest.mark.parametrize("name", ["", "ab", "has space@x.in", "tab\tname", "new\nline"])
    def test_refuses_what_the_login_form_cannot_match(self, name: str) -> None:
        assert cli.username_problem(name)


class TestPassword:
    def test_accepts_a_long_password(self) -> None:
        assert cli.password_problem(GOOD_PASSWORD) is None

    def test_refuses_a_short_one(self) -> None:
        assert "shorter than 12" in cli.password_problem("short-pass1")

    def test_refuses_more_than_bcrypt_hashes(self) -> None:
        assert "72 bytes" in cli.password_problem("x" * 73)

    def test_counts_bytes_not_characters(self) -> None:
        # 25 Devanagari characters are 75 UTF-8 bytes.
        assert "72 bytes" in cli.password_problem("क" * 25)

    def test_refuses_the_published_placeholder(self) -> None:
        assert "placeholder" in cli.password_problem("change-me-in-production")

    def test_refuses_surrounding_whitespace(self) -> None:
        assert "whitespace" in cli.password_problem(f" {GOOD_PASSWORD}")

    def test_the_reason_never_quotes_the_password(self) -> None:
        secret = "change-me-but-secret-123"
        assert secret not in cli.password_problem(secret)


class TestReadCredentials:
    def test_returns_the_trimmed_username_and_the_password(self) -> None:
        line, secret = _prompts("  ops@grosint.in ", GOOD_PASSWORD, GOOD_PASSWORD)
        assert cli.read_credentials(line, secret) == ("ops@grosint.in", GOOD_PASSWORD)

    def test_refuses_a_mismatched_repeat(self) -> None:
        line, secret = _prompts("ops@grosint.in", GOOD_PASSWORD, GOOD_PASSWORD + "x")
        with pytest.raises(cli.SuperAdminError, match="differ"):
            cli.read_credentials(line, secret)

    def test_refuses_a_bad_username_before_asking_for_a_password(self) -> None:
        line, secret = _prompts("bad name")
        with pytest.raises(cli.SuperAdminError, match="username"):
            cli.read_credentials(line, secret)


class TestCreate:
    @pytest.mark.asyncio
    async def test_inserts_a_super_admin_with_no_organisation(self) -> None:
        conn = _conn()
        user_id = await cli.create_superadmin(conn, "ops@grosint.in", GOOD_PASSWORD)

        assert user_id == "new-user-id"
        insert = conn.fetchval.await_args_list[2]
        sql, _id, username, password_hash, role, org_id, *_ = insert.args
        assert sql == users_db.SQL_CREATE_USER
        assert username == "ops@grosint.in"
        assert role == "super-admin"
        assert org_id is None, "the super-admin reads no organisation's data"
        assert password_hash != GOOD_PASSWORD
        assert bcrypt.checkpw(GOOD_PASSWORD.encode(), password_hash.encode())

    @pytest.mark.asyncio
    async def test_takes_the_lock_before_checking(self) -> None:
        conn = _conn()
        await cli.create_superadmin(conn, "ops@grosint.in", GOOD_PASSWORD)
        conn.execute.assert_awaited_once_with(cli.SQL_LOCK)

    @pytest.mark.asyncio
    async def test_refuses_when_a_super_admin_already_exists(self) -> None:
        conn = _conn(superadmin="first@grosint.in")
        with pytest.raises(cli.SuperAdminError, match="already exists"):
            await cli.create_superadmin(conn, "second@grosint.in", GOOD_PASSWORD)
        assert conn.fetchval.await_count == 1, "nothing is inserted"

    @pytest.mark.asyncio
    async def test_refuses_an_existing_username_and_writes_nothing(self) -> None:
        conn = _conn(username_taken=True)
        with pytest.raises(cli.SuperAdminError, match="already exists"):
            await cli.create_superadmin(conn, "ops@grosint.in", GOOD_PASSWORD)
        assert conn.fetchval.await_count == 2
        assert conn.fetchval.await_args.args == (cli.SQL_USERNAME_EXISTS, "ops@grosint.in")


class _Transaction:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _Acquire:
    def __init__(self, conn: AsyncMock) -> None:
        self._conn = conn

    async def __aenter__(self) -> AsyncMock:
        return self._conn

    async def __aexit__(self, *exc: object) -> bool:
        return False


def _db(monkeypatch: pytest.MonkeyPatch, conn: AsyncMock) -> MagicMock:
    """Patch the pool factory; the returned pool's close() records the shutdown."""
    conn.transaction = MagicMock(return_value=_Transaction())
    pool = MagicMock()
    pool.acquire = MagicMock(return_value=_Acquire(conn))
    pool.close = AsyncMock()
    monkeypatch.setattr(cli, "create_db_pool", AsyncMock(return_value=pool))
    return pool


def _terminal(
    monkeypatch: pytest.MonkeyPatch, *, raises: type[BaseException] | None = None
) -> None:
    tty = MagicMock()
    tty.isatty.return_value = True
    monkeypatch.setattr(cli.sys, "stdin", tty)

    def read() -> tuple[str, str]:
        if raises:
            raise raises
        return "ops@grosint.in", GOOD_PASSWORD

    monkeypatch.setattr(cli, "read_credentials", read)


class TestEntryPoint:
    @pytest.mark.asyncio
    async def test_refuses_without_a_terminal(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """getpass echoes the password when stdin is not a terminal."""
        monkeypatch.setattr(cli.sys, "stdin", io.StringIO(f"ops@grosint.in\n{GOOD_PASSWORD}\n"))
        connect = AsyncMock()
        monkeypatch.setattr(cli, "create_db_pool", connect)

        assert await cli._run() == 2
        assert "interactively" in capsys.readouterr().err
        connect.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_success_closes_the_connection(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _terminal(monkeypatch)
        pool = _db(monkeypatch, _conn())
        assert await cli._run() == 0
        pool.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_refusal_exits_1_and_closes_the_connection(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _terminal(monkeypatch)
        pool = _db(monkeypatch, _conn(superadmin="first@grosint.in"))
        assert await cli._run() == 1
        assert "already exists" in capsys.readouterr().err
        pool.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_unique_violation_is_reported_as_a_refusal(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _terminal(monkeypatch)
        conn = _conn()
        conn.fetchval.side_effect = [None, None, cli.asyncpg.UniqueViolationError("dup")]
        _db(monkeypatch, conn)
        assert await cli._run() == 1
        assert "already exists" in capsys.readouterr().err

    @pytest.mark.asyncio
    @pytest.mark.parametrize("interrupt", [EOFError, KeyboardInterrupt])
    async def test_a_cancelled_prompt_exits_cleanly(
        self, monkeypatch: pytest.MonkeyPatch, interrupt: type[BaseException]
    ) -> None:
        _terminal(monkeypatch, raises=interrupt)
        connect = AsyncMock()
        monkeypatch.setattr(cli, "create_db_pool", connect)
        assert await cli._run() == 1
        connect.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_unexpected_error_names_its_class_only(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _terminal(monkeypatch)
        monkeypatch.setattr(
            cli, "create_db_pool", AsyncMock(side_effect=OSError(f"boom {GOOD_PASSWORD}"))
        )
        assert await cli._run() == 1
        captured = capsys.readouterr()
        assert "OSError" in captured.err
        assert GOOD_PASSWORD not in captured.err + captured.out

    def test_the_make_target_runs_it_in_the_api_container_with_a_terminal(self) -> None:
        makefile = (_repo_root() / "Makefile").read_text()
        recipe = makefile.split("\ncreate-superadmin:\n", 1)[1].split("\n\n", 1)[0]
        assert "exec api python -m anveshak.api.create_superadmin" in recipe
        assert "exec -T" not in recipe, "-T removes the terminal and getpass would echo"
