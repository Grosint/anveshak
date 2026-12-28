"""scripts/deploy.sh migrates before it starts new code, and rolls back the schema.

Two defects this pins:

The deploy ran `up -d` before `make migrate`, so new code started on the old
schema, against the infrastructure-first rule. `make migrate` also ran
`alembic upgrade head` by `exec` in the running api container, so the
migrations it saw were whichever image was running, not the one just built.
The deploy now backs up, builds, migrates in a one-off container from the new
image, then starts services and waits on their healthchecks.

Rollback was `git checkout HEAD~1`, which leaves the schema migrated forward
and runs the old code on it. Rollback now restores PostgreSQL from the backup
taken before the deploy, with every writer stopped first.

The compose command comes from the Makefile (`make print-compose`), never
from a second copy in deploy.sh, so a deploy and a manual make target run the
same stack with the same deployment profile. ADR 0010.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit


def _repo_root() -> Path:
    for path in Path(__file__).resolve().parents:
        if (path / "uv.lock").is_file() and (path / "scripts").is_dir():
            return path
    raise RuntimeError("repository root not found above this test")


SCRIPTS = _repo_root() / "scripts"
MAKEFILE = (_repo_root() / "Makefile").read_text()
DEPLOY = (SCRIPTS / "deploy.sh").read_text()
RESTORE = (SCRIPTS / "restore.sh").read_text()


def _function_body(script: str, name: str) -> str:
    match = re.search(rf"^{name}\(\) \{{\n(.*?)^\}}", script, re.MULTILINE | re.DOTALL)
    assert match, f"function {name}() not found in deploy.sh"
    return match.group(1)


def _commands(body: str) -> str:
    """The body with comment lines removed, so a comment cannot satisfy a check."""
    return "\n".join(line for line in body.splitlines() if not line.lstrip().startswith("#"))


def _position(body: str, needle: str) -> int:
    index = body.find(needle)
    assert index != -1, f"{needle!r} not found"
    return index


class TestDeployOrder:
    BODY = _commands(_function_body(DEPLOY, "deploy"))

    def test_backup_build_migrate_up_health_in_order(self) -> None:
        steps = [
            "load_compose",
            "make --no-print-directory backup BACKUP_ARGS=--postgres-only",
            "compose build",
            "make --no-print-directory migrate-oneoff",
            "compose up -d --remove-orphans",
            "make health",
        ]
        positions = [_position(self.BODY, step) for step in steps]
        assert positions == sorted(positions), dict(zip(steps, positions, strict=True))

    def test_migrates_in_one_off_container_from_new_image(self) -> None:
        assert "make --no-print-directory migrate-oneoff" in self.BODY
        assert "make migrate\n" not in self.BODY
        assert "exec" not in self.BODY
        target = re.search(
            r"^migrate-oneoff:\n(.*?)(?:\n\n|\Z)", MAKEFILE, re.MULTILINE | re.DOTALL
        )
        assert target, "migrate-oneoff target missing from the Makefile"
        assert "$(COMPOSE) run --rm --no-deps api alembic upgrade head" in target.group(1)

    def test_startup_waits_on_healthchecks(self) -> None:
        up = re.search(r"compose up -d --remove-orphans[^\n]*", self.BODY)
        assert up and "--wait" in up.group(0)

    def test_records_backup_before_migrating(self) -> None:
        assert _position(self.BODY, 'cat > "${STATE_FILE}"') < _position(
            self.BODY, "migrate-oneoff"
        )

    def test_errtrace_so_traps_fire_inside_functions(self) -> None:
        assert re.search(r"^set -Eeuo pipefail$", DEPLOY, re.MULTILINE)


class TestRollback:
    BODY = _commands(_function_body(DEPLOY, "rollback"))

    def test_rollback_is_not_a_bare_checkout(self) -> None:
        assert "HEAD~1" not in DEPLOY

    def test_stops_writers_then_restores_then_starts(self) -> None:
        steps = [
            "load_compose",
            'git checkout --detach "${PREV_REV}"',
            "compose stop $(app_services)",
            '"${restore_script}" --postgres-only',
            "compose up -d --remove-orphans",
        ]
        positions = [_position(self.BODY, step) for step in steps]
        assert positions == sorted(positions), dict(zip(steps, positions, strict=True))

    def test_app_services_excludes_only_postgres(self) -> None:
        assert "app_services() { compose config --services | grep -vx postgres; }" in DEPLOY


class TestDeployRecordIsData:
    def test_rollback_never_sources_the_record(self) -> None:
        body = _commands(_function_body(DEPLOY, "rollback"))
        assert '. "${STATE_FILE}"' not in body
        assert "state_value PREV_REV" in body
        assert "^[0-9a-f]{40}$" in body

    def test_backup_target_is_not_the_restore_variable(self) -> None:
        """`make restore BACKUP_DIR=...` exports BACKUP_DIR; a backup must not write there."""
        backup = (SCRIPTS / "backup.sh").read_text()
        assert 'BACKUP_DIR="${ANVESHAK_BACKUP_TARGET:-' in backup
        assert 'BACKUP_DIR="${BACKUP_DIR:-' not in backup
        assert "Refusing to overwrite an existing backup" in backup
        assert "ANVESHAK_BACKUP_TARGET=" in _commands(_function_body(DEPLOY, "deploy"))


class TestComposeCommandHasOneDefinition:
    def test_deploy_builds_no_compose_command_of_its_own(self) -> None:
        commands = _commands(DEPLOY)
        assert "docker compose" not in commands
        assert "--env-file" not in commands
        assert 'COMPOSE_CMD="$(make -s --no-print-directory print-compose)"' in commands

    def test_deploy_refuses_an_unset_deployment_profile(self) -> None:
        body = _commands(_function_body(DEPLOY, "load_compose"))
        assert "print-deploy-env" in body
        assert "die" in body

    def test_deploy_checks_the_gpu_before_touching_anything(self) -> None:
        """A missing nvidia runtime fails before the backup, not at the first GPU container."""
        body = _commands(_function_body(DEPLOY, "load_compose"))
        assert "make -s --no-print-directory gpu-check || die" in body
        deploy = _commands(_function_body(DEPLOY, "deploy"))
        assert _position(deploy, "load_compose") < _position(
            deploy, "make --no-print-directory backup"
        )

    def test_rollback_refuses_a_commit_from_before_the_gpu_split(self) -> None:
        """That commit's compose.prod.yml reserves a GPU a CPU VM lacks."""
        body = _commands(_function_body(DEPLOY, "rollback"))
        guard = _position(body, 'git cat-file -e "${PREV_REV}:infra/compose.gpu.yml"')
        assert guard < _position(body, 'git checkout --detach "${PREV_REV}"')

    def test_rollback_refuses_a_commit_without_the_profile(self) -> None:
        body = _commands(_function_body(DEPLOY, "rollback"))
        assert 'git cat-file -e "${PREV_REV}:infra/env/${deploy_env}.env"' in body

    @pytest.mark.parametrize("script", ["backup.sh", "restore.sh"])
    def test_backup_and_restore_take_compose_from_the_makefile(self, script: str) -> None:
        text = (SCRIPTS / script).read_text()
        assert 'COMPOSE="${COMPOSE:-' in text
        target = "backup" if script == "backup.sh" else "restore"
        assert f'COMPOSE="$(COMPOSE)" bash scripts/{script}' in MAKEFILE, target


class TestRestoreScript:
    def test_pg_restore_fails_hard(self) -> None:
        assert "--exit-on-error" in RESTORE
        assert "--single-transaction" in RESTORE
        assert "usually harmless" not in RESTORE

    def test_drop_terminates_connected_sessions(self) -> None:
        assert "DROP DATABASE IF EXISTS anveshak WITH (FORCE);" in RESTORE

    def test_media_restores_into_the_volume_backup_reads(self) -> None:
        assert "anveshak_media_store" not in RESTORE
        assert "anveshak_vision_media" in RESTORE
