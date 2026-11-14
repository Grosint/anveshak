#!/usr/bin/env python3
"""Verify that every variable in .env.example reaches a container.

AGENTS.md, "Compose environment forwarding": every env var a service reads MUST
appear in that service's compose `environment:` block. A missing var does not
error. Pydantic falls back to the code default, so the feature silently runs on
a value nobody chose, and tuning `.env` does nothing while looking correct.

This checks the reverse direction, which is the one that bites: a variable
documented in `.env.example` that `infra/compose.yml` never references. Either
compose is missing the forward, or the variable is dead and should be deleted.

It also checks the committed deployment profiles in `infra/env/` (ADR 0010):
every key a profile sets must be documented in `.env.example` and forwarded by
compose, or the profile silently changes nothing.

Both failures are reported separately, because the fixes are opposite:

  UNFORWARDED  a settings field or os.getenv() reader exists  -> add to compose
  DEAD         nothing in the tree reads it                   -> delete from .env*

Usage:
    python scripts/verify_env_forwarding.py
    make verify-env
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

ENV_EXAMPLE = REPO_ROOT / ".env.example"
COMPOSE = REPO_ROOT / "infra" / "compose.yml"
# Committed deployment profiles layered over .env (ADR 0010).
PROFILE_DIR = REPO_ROOT / "infra" / "env"
# The profiles that must exist. A missing one would let the check below pass
# over nothing, which is how a gitignored profile went unnoticed.
REQUIRED_PROFILES = ("preprod.env", "production.env")
SOURCE_ROOTS = (REPO_ROOT / "services", REPO_ROOT / "sdk")

# Variables that are deliberately not in compose.yml, with a reason each.
# Deny by default: anything not listed here must be forwarded or deleted.
EXEMPT_VARS: dict[str, str] = {
    # Consumed by the Makefile and helper scripts on the host, never inside a
    # container. Forwarding them would imply a service reads them, which is worse.
    "ANVESHAK_ALLOW_LIVE": "host-only guard for scripts/seed_demo.py --live",
    "COMPOSE_PROJECT_NAME": "read by the docker compose CLI itself, not by a service",
    # Read on the host by scripts/seed_demo_org.py before any container is
    # involved. A service that could read a demonstration password would be a
    # service that could seed accounts, which none of them should be.
    "ANVESHAK_DEMO_ANALYST_USERNAME": "host-only, read by scripts/seed_demo_org.py",
    "ANVESHAK_DEMO_ANALYST_PASSWORD": "host-only, read by scripts/seed_demo_org.py",
    "ANVESHAK_DEMO_ADMIN_USERNAME": "host-only, read by scripts/seed_demo_org.py",
    "ANVESHAK_DEMO_ADMIN_PASSWORD": "host-only, read by scripts/seed_demo_org.py",
    "ANVESHAK_DEMO_SUPERADMIN_USERNAME": "host-only, read by scripts/seed_demo_org.py",
    "ANVESHAK_DEMO_SUPERADMIN_PASSWORD": "host-only, read by scripts/seed_demo_org.py",
    "ANVESHAK_ALLOW_DEMO_SEED": "host-only opt-in for seeding demo accounts outside development",
    "ANVESHAK_ALLOW_REPLAY_RESET": "host-only guard for scripts/replay_corpus.py --reset",
    # The organisation a host-side run belongs to, read by the corpus import,
    # the Replay, the Source rubric and the demonstration assertions. A service
    # that read it would be a service scoping itself from a file rather than
    # from the request, which is the opposite of how org scope works here.
    "SEED_ORG_ID": "host-only default --org-id for the corpus, Replay and assertion scripts",
    # The deployment's public domain, set by the committed profiles in
    # infra/env/. Host-side configuration: `make nginx-install` renders the
    # host nginx config from it, and no service reads it. API_ALLOWED_ORIGINS
    # carries the domain-derived value the api does read.
    "ANVESHAK_DOMAIN": "host-only, rendered into host nginx by make nginx-install",
    "DEPLOY_ENV": "host-only, picks the infra/env/ profile the Makefile and deploy.sh layer",
    "ANVESHAK_GPU": "host-only, the Makefile adds infra/compose.gpu.yml when true",
}

# Matches `FOO=` at the start of a line in a .env file.
_ENV_ASSIGN = re.compile(r"^([A-Z][A-Z0-9_]*)=")
# Matches `${FOO}` / `${FOO:-default}` interpolation in compose.
_COMPOSE_INTERP = re.compile(r"\$\{([A-Z][A-Z0-9_]*)")
# Matches a `FOO: value` key inside an indented compose environment block.
_COMPOSE_KEY = re.compile(r"^\s{4,}([A-Z][A-Z0-9_]*):", re.MULTILINE)
# Matches os.getenv("FOO") / os.environ["FOO"] / os.environ.get("FOO").
_OS_ENV = re.compile(r"os\.(?:getenv|environ(?:\.get)?)\(?\[?[\"']([A-Z][A-Z0-9_]*)[\"']")


def env_example_vars() -> dict[str, int]:
    """Return {VAR: line number} for every assignment in .env.example."""
    found: dict[str, int] = {}
    for lineno, line in enumerate(ENV_EXAMPLE.read_text().splitlines(), start=1):
        match = _ENV_ASSIGN.match(line.strip())
        if match:
            found.setdefault(match.group(1), lineno)
    return found


def compose_vars() -> set[str]:
    """Return every env var compose.yml interpolates or declares."""
    text = COMPOSE.read_text()
    return set(_COMPOSE_INTERP.findall(text)) | set(_COMPOSE_KEY.findall(text))


def settings_fields() -> set[str]:
    """Return the upper-cased name of every BaseSettings field in the tree.

    pydantic-settings maps a field `foo_bar` to the env var `FOO_BAR` under the
    empty env_prefix every settings class in this repo uses.
    """
    names: set[str] = set()
    for root in SOURCE_ROOTS:
        for path in root.rglob("*.py"):
            try:
                tree = ast.parse(path.read_text())
            except (SyntaxError, UnicodeDecodeError):
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.ClassDef):
                    continue
                if not _is_settings_class(node):
                    continue
                for stmt in node.body:
                    if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                        names.add(stmt.target.id.upper())
    return names


def _is_settings_class(node: ast.ClassDef) -> bool:
    """True if the class inherits from something named *Settings."""
    for base in node.bases:
        if isinstance(base, ast.Name) and base.id.endswith("Settings"):
            return True
        if isinstance(base, ast.Attribute) and base.attr.endswith("Settings"):
            return True
    return False


def os_env_readers() -> set[str]:
    """Return every env var read directly via os.getenv/os.environ."""
    names: set[str] = set()
    for root in SOURCE_ROOTS:
        for path in root.rglob("*.py"):
            try:
                names.update(_OS_ENV.findall(path.read_text()))
            except UnicodeDecodeError:
                continue
    return names


def profile_keys(path: Path) -> dict[str, int]:
    """Return {VAR: line number} for every assignment in a profile file."""
    found: dict[str, int] = {}
    for lineno, line in enumerate(path.read_text().splitlines(), start=1):
        match = _ENV_ASSIGN.match(line.strip())
        if match:
            found.setdefault(match.group(1), lineno)
    return found


def profile_problems() -> list[str]:
    """Return one line per profile key that is undocumented or unforwarded.

    A profile key absent from .env.example is a setting nobody can look up. A
    profile key compose never forwards is silently ignored: the profile looks
    like it changes the deployment and changes nothing.
    """
    declared = set(env_example_vars())
    forwarded = compose_vars()
    problems: list[str] = []
    for name in REQUIRED_PROFILES:
        if not (PROFILE_DIR / name).is_file():
            problems.append(f"infra/env/{name} is missing; it must be committed (ADR 0010)")
    for path in sorted(PROFILE_DIR.glob("*.env")):
        rel = path.relative_to(REPO_ROOT)
        for var, lineno in sorted(profile_keys(path).items()):
            if var not in declared:
                problems.append(f"{var}  ({rel}:{lineno}) is not documented in .env.example")
            if var not in forwarded and var not in EXEMPT_VARS:
                problems.append(f"{var}  ({rel}:{lineno}) is never forwarded by infra/compose.yml")
    return problems


def main() -> int:
    declared = env_example_vars()
    forwarded = compose_vars()
    readers = settings_fields() | os_env_readers()

    unforwarded: list[tuple[str, int]] = []
    dead: list[tuple[str, int]] = []

    for var, lineno in sorted(declared.items()):
        if var in forwarded or var in EXEMPT_VARS:
            continue
        (unforwarded if var in readers else dead).append((var, lineno))

    profiles = profile_problems()

    if not unforwarded and not dead and not profiles:
        print(f"OK: all {len(declared)} .env.example vars are forwarded in infra/compose.yml")
        print("OK: every infra/env/*.env profile key is documented and forwarded")
        return 0

    if profiles:
        print(f"\nPROFILE ({len(profiles)}) - deployment profile keys that change nothing.\n")
        for line in profiles:
            print(f"  {line}")
        print("\n  Fix: document the key in .env.example and forward it in compose.")

    if unforwarded:
        print(
            f"\nUNFORWARDED ({len(unforwarded)}) — a service reads these, compose never passes them."
        )
        print("The service silently uses its code default and .env has no effect.\n")
        for var, lineno in unforwarded:
            print(f"  {var}  (.env.example:{lineno})")
        print("\n  Fix: add to the environment: block of the service that reads it, as")
        print("       VAR: ${VAR:-<same default as settings.py>}")

    if dead:
        print(f"\nDEAD ({len(dead)}) — nothing in services/ or sdk/ reads these.")
        print("Tuning them does nothing but looks correct.\n")
        for var, lineno in dead:
            print(f"  {var}  (.env.example:{lineno})")
        print("\n  Fix: delete from .env and .env.example, or wire up a reader.")

    print(
        f"\nFAILED: {len(unforwarded) + len(dead)} of {len(declared)} vars unaccounted for, "
        f"{len(profiles)} profile problem(s)"
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
