"""Every make target that starts the application migrates the schema first.

pytest.mark.unit -- runs make in dry mode only, no docker is touched.

On a fresh PostgreSQL volume, a service started before the migration reads a
table that does not exist yet. scrape-social-scheduler crash-looped eight times
on `relation "topics" does not exist` until `make migrate` ran by hand. The
AGENTS.md rule is infrastructure first: PostgreSQL healthy, then migrate, then
the application. See learned/makefile-infrastructure-first-setup.md.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]

MIGRATE = "alembic upgrade head"
APP_START = "up -d --remove-orphans"
POSTGRES_START = "up -d --wait postgres"


def _dry_run(*args: str) -> list[str]:
    """The commands make would run, one per line, without running them."""
    if shutil.which("make") is None:
        pytest.skip("make is not installed")
    result = subprocess.run(
        ["make", "-n", "-s", "--no-print-directory", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout.splitlines()


def _first(lines: list[str], needle: str) -> int:
    for index, line in enumerate(lines):
        if needle in line:
            return index
    raise AssertionError(f"{needle!r} not in the recipe:\n" + "\n".join(lines))


def _app_start(lines: list[str]) -> int:
    """The line that starts every service, not one named service."""
    for index, line in enumerate(lines):
        if " up -d " in line and line.rstrip().endswith("--remove-orphans"):
            return index
    raise AssertionError(f"no {APP_START!r} in the recipe:\n" + "\n".join(lines))


TARGETS = [
    pytest.param(("up-dev", "DEPLOY_ENV="), id="up-dev"),
    pytest.param(("up-obs", "DEPLOY_ENV="), id="up-obs"),
    pytest.param(("up-vision", "DEPLOY_ENV="), id="up-vision"),
    pytest.param(("up-bridge", "DEPLOY_ENV="), id="up-bridge"),
    pytest.param(("up-prod", "DEPLOY_ENV=preprod", "ANVESHAK_GPU=false"), id="up-prod"),
]


@pytest.mark.parametrize("args", TARGETS)
def test_the_schema_is_migrated_before_the_application_starts(args):
    lines = _dry_run(*args)
    postgres = _first(lines, POSTGRES_START)
    migrate = _first(lines, MIGRATE)
    assert postgres < migrate < _app_start(lines)


@pytest.mark.parametrize("args", TARGETS)
def test_the_migration_uses_the_image_about_to_run(args):
    """`exec` into a running api would use the old image and migrate nothing."""
    lines = _dry_run(*args)
    migrate = lines[_first(lines, MIGRATE)]
    assert "run --rm --no-deps api" in migrate


def test_setup_waits_on_health_rather_than_sleeping():
    lines = _dry_run("setup")
    assert not any("sleep " in line for line in lines)
    assert any("up -d --wait" in line and "postgres" in line for line in lines)
    assert _first(lines, MIGRATE) < _app_start(lines)


def test_setup_migrates_the_test_database_without_hiding_a_failure():
    """api is not running at that step, so `exec` into it always failed."""
    recipe = (REPO_ROOT / "Makefile").read_text().split("\nsetup:", 1)[1]
    recipe = recipe.split("\n\n", 1)[0]
    line = next(line for line in recipe.splitlines() if "migrate-test" in line)
    assert "|| true" not in line and "2>/dev/null" not in line
    command = " ".join(_dry_run("migrate-test")).replace("\\", " ")
    assert "run --rm --no-deps -e POSTGRES_URL=" in command


def test_postgres_is_healthy_only_once_it_accepts_tcp():
    """On a fresh volume the init server listens on the socket alone, then
    restarts. A socket-only check reports healthy inside that window, and the
    migration that follows is refused on postgres:5432."""
    import yaml

    compose = yaml.safe_load((REPO_ROOT / "infra" / "compose.yml").read_text())
    check = " ".join(compose["services"]["postgres"]["healthcheck"]["test"])
    assert "-h 127.0.0.1" in check
