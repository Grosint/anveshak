"""Service images install the versions uv.lock pins, not whatever is newest.

The Python Dockerfiles ran `uv pip install --system .`, which resolves each
service's open ranges (`spacy>=3.7`) against PyPI at build time and ignores
uv.lock. Every rebuild was therefore a fresh resolution: the images drifted
from the lock by dozens of packages, so the test suite never ran against
what shipped, and a rebuild on 2026-10-25 pulled preshed 3.0.14, with which
spaCy cannot load en_core_web_md and the analyse worker crash-looped.

Each image now exports uv.lock to a constraints file in its builder stage
and sets UV_CONSTRAINT before its first install, so every `uv pip install`
in the file is held to the lock, including any added later. PIP_CONSTRAINT
covers what still goes through pip, such as `python -m spacy download`.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit


def _repo_root() -> Path:
    for path in Path(__file__).resolve().parents:
        if (path / "uv.lock").is_file() and (path / "services").is_dir():
            return path
    raise RuntimeError("repository root not found above this test")


REPO_ROOT = _repo_root()
PYTHON_DOCKERFILES = sorted(
    path
    for path in (REPO_ROOT / "services").glob("*/Dockerfile")
    if "uv pip install" in path.read_text()
)


def _logical_lines(path: Path) -> list[str]:
    """Dockerfile instructions with backslash continuations joined."""
    return [
        " ".join(line.split())
        for line in re.sub(r"\\\n", " ", path.read_text()).splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def test_every_python_service_image_is_checked():
    """Guards the scan: a glob that matched nothing would pass vacuously."""
    names = {path.parent.name for path in PYTHON_DOCKERFILES}
    assert {"analyst", "api", "reporter", "scraper", "social", "vision"} <= names


@pytest.mark.parametrize("dockerfile", PYTHON_DOCKERFILES, ids=lambda p: p.parent.name)
def test_every_install_is_constrained_by_the_lock(dockerfile: Path):
    lines = _logical_lines(dockerfile)
    installs = [i for i, line in enumerate(lines) if "uv pip install" in line]
    exports = [i for i, line in enumerate(lines) if "uv export" in line and "--frozen" in line]
    constraint = [
        i
        for i, line in enumerate(lines)
        if line.startswith("ENV") and "UV_CONSTRAINT=" in line and "PIP_CONSTRAINT=" in line
    ]

    assert any(line.startswith("COPY") and "uv.lock" in line.split() for line in lines), (
        "uv.lock is not copied into the build"
    )
    assert exports, "no `uv export --frozen` turns uv.lock into constraints"
    # Without the extras, a package only an extra pulls in is unconstrained.
    assert "--all-extras" in lines[exports[0]], "the export leaves out optional extras"
    assert constraint, "UV_CONSTRAINT and PIP_CONSTRAINT are not set, so installs ignore the lock"
    assert constraint[0] < installs[0], "UV_CONSTRAINT is set after the first install"
    assert exports[0] < installs[0], "constraints are exported after the first install"


@pytest.mark.parametrize("dockerfile", PYTHON_DOCKERFILES, ids=lambda p: p.parent.name)
def test_installs_name_only_locked_projects(dockerfile: Path):
    """A package named on the install line but in no pyproject is never locked.

    Constraints only bind packages the lock knows. vision once installed
    onnxscript and optimum this way, so they drifted while all else was held.
    torch is the exception: it comes first from the CPU index, at the version
    the lock pins, which is why its name appears on that line.
    """
    allowed = {"torch", "torchvision"}
    for line in _logical_lines(dockerfile):
        if "uv pip install" not in line:
            continue
        for command in line.split("&&"):
            if "uv pip install" not in command:
                continue
            words = command.split("uv pip install", 1)[1].split()
            skip_next = False
            for word in words:
                if skip_next:
                    skip_next = False
                    continue
                if word in {"--index-url", "--extra-index-url", "-c", "--constraints"}:
                    skip_next = True
                    continue
                if word.startswith("-"):
                    continue
                bare = word.strip("\"'")
                is_project = bare.startswith((".", "/"))
                assert is_project or bare in allowed, (
                    f"{dockerfile.parent.name} installs {bare!r} by name; declare it in a "
                    "pyproject.toml so uv.lock pins it"
                )


@pytest.mark.parametrize("dockerfile", PYTHON_DOCKERFILES, ids=lambda p: p.parent.name)
def test_the_uv_binary_is_pinned(dockerfile: Path):
    """A moving uv can read the same lock differently, or not at all."""
    sources = re.findall(r"ghcr\.io/astral-sh/uv:(\S+)", dockerfile.read_text())
    assert sources, "uv is not copied from the astral-sh image"
    for tag in sources:
        assert re.fullmatch(r"\d+\.\d+\.\d+", tag), f"uv image tag {tag!r} is not a version"
