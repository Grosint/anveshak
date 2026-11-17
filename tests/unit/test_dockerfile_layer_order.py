"""Service images install third-party dependencies before they copy source.

Docker reuses a cached layer only while that instruction and every one before
it are unchanged, and a COPY changes whenever any file it copies does. The
Python Dockerfiles copied the service source and then ran
`uv pip install --system .`, so editing one line of analyst code invalidated
the install layer and every build downloaded torch, transformers and spaCy
again from PyPI. With UV_NO_CACHE=1 nothing was reused across builds either,
and on a slow network the analyst build timed out.

Each builder stage now installs the service's locked third-party dependencies
from pyproject.toml and uv.lock alone, then copies `sdk/` and the service
package, and installs those two with `--no-deps`. A code edit rebuilds only
that last step. A uv cache mount keeps wheels across builds, so a uv.lock
change downloads only the packages that changed.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest
from packaging.markers import Marker
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name

pytestmark = pytest.mark.unit

UV_CACHE_MOUNT = "--mount=type=cache,target=/root/.cache/uv"
# Wheels whose PyPI metadata carries CUDA under a Linux marker. The images take
# them from the CPU index, so the export must prune them. See hardware.md.
CUDA_CARRYING = ("torch", "torchvision")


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


def _builder_stage(path: Path) -> list[str]:
    """Builder-stage instructions with backslash continuations joined.

    Comment lines go first, so a comment inside a RUN continuation cannot split
    the instruction and hide the part after it.
    """
    code = "\n".join(
        line for line in path.read_text().splitlines() if not line.lstrip().startswith("#")
    )
    lines = [
        " ".join(line.split()) for line in re.sub(r"\\\n", " ", code).splitlines() if line.strip()
    ]
    stages = [i for i, line in enumerate(lines) if line.startswith("FROM ")]
    builder = next((i for i in stages if line_is_builder(lines[i])), None)
    assert builder is not None, f"{path.parent.name} has no `AS builder` stage"
    end = next((i for i in stages if i > builder), len(lines))
    return lines[builder:end]


def line_is_builder(line: str) -> bool:
    return line.lower().split()[-2:] == ["as", "builder"]


def _copies_source(line: str) -> bool:
    """A COPY that brings in code, as opposed to dependency manifests."""
    if not line.startswith("COPY ") or "--from=" in line:
        return False
    sources = [word for word in line.split()[1:-1] if not word.startswith("--")]
    return any(not src.endswith(("pyproject.toml", "uv.lock")) for src in sources)


def _requirements_export(lines: list[str]) -> str:
    exports = [
        command.strip()
        for line in lines
        for command in line.split("&&")
        if "uv export" in command and "requirements.txt" in command
    ]
    assert len(exports) == 1, "expected exactly one export to /workspace/requirements.txt"
    return exports[0]


def _service_project(dockerfile: Path) -> dict:
    return tomllib.loads((dockerfile.parent / "pyproject.toml").read_text())["project"]


def test_every_python_service_image_is_checked() -> None:
    """Guards the scan: a glob that matched nothing would pass vacuously."""
    names = {path.parent.name for path in PYTHON_DOCKERFILES}
    assert {"analyst", "api", "reporter", "scraper", "social", "vision"} <= names


@pytest.mark.parametrize("dockerfile", PYTHON_DOCKERFILES, ids=lambda p: p.parent.name)
def test_dependencies_install_before_source_is_copied(dockerfile: Path) -> None:
    lines = _builder_stage(dockerfile)
    first_source = next((i for i, line in enumerate(lines) if _copies_source(line)), None)
    assert first_source is not None, "the builder stage never copies the service source"

    dependency_installs = [
        i
        for i, line in enumerate(lines)
        if "uv pip install" in line and "-r /workspace/requirements.txt" in line
    ]
    assert dependency_installs, "no install from the exported requirements file"
    assert dependency_installs[0] < first_source, (
        "third-party dependencies are installed after the source is copied, so any "
        "code change downloads them all again"
    )


@pytest.mark.parametrize("dockerfile", PYTHON_DOCKERFILES, ids=lambda p: p.parent.name)
def test_only_project_installs_follow_the_source_copy(dockerfile: Path) -> None:
    """After the source COPY, anything that downloads runs on every code edit."""
    lines = _builder_stage(dockerfile)
    first_source = next(i for i, line in enumerate(lines) if _copies_source(line))
    for line in lines[first_source:]:
        if not line.startswith("RUN "):
            continue
        # Check each chained command, so `&& pip download ...` cannot ride along.
        for command in line.removeprefix("RUN ").split("&&"):
            words = [w for w in command.split() if not w.startswith("--mount=")]
            assert words[:3] == ["uv", "pip", "install"] and "--no-deps" in words, (
                f"{command.strip()!r} runs after the source is copied; move it above "
                "the source COPY or make it a --no-deps install of the project"
            )
            assert "-r" not in words and "--requirement" not in words, (
                f"{command.strip()!r} installs requirements after the source COPY"
            )


@pytest.mark.parametrize("dockerfile", PYTHON_DOCKERFILES, ids=lambda p: p.parent.name)
def test_uv_keeps_its_cache_between_builds(dockerfile: Path) -> None:
    lines = _builder_stage(dockerfile)
    assert not any("UV_NO_CACHE=1" in line for line in lines), (
        "UV_NO_CACHE=1 throws the wheel cache away, so every rebuild downloads again"
    )
    for line in lines:
        if line.startswith("RUN ") and "uv pip install" in line:
            assert UV_CACHE_MOUNT in line, f"{line!r} does not mount the uv cache"


@pytest.mark.parametrize("dockerfile", PYTHON_DOCKERFILES, ids=lambda p: p.parent.name)
def test_each_image_exports_its_own_package(dockerfile: Path) -> None:
    """A copy-pasted --package builds fine and fails at runtime with ImportError."""
    export = _requirements_export(_builder_stage(dockerfile))
    package = _service_project(dockerfile)["name"]
    assert f"--package {package}" in export, f"the export does not name {package}"


@pytest.mark.parametrize("dockerfile", PYTHON_DOCKERFILES, ids=lambda p: p.parent.name)
def test_the_export_prunes_cuda_and_keeps_extras(dockerfile: Path) -> None:
    """Without --prune the export lists nvidia-*, cuda-* and triton by name.

    Roughly 10 GB of CUDA a CPU host cannot run. And an extra the old
    `.[extra]` install pulled in has to be named on the export, or the image
    silently loses it.
    """
    export = _requirements_export(_builder_stage(dockerfile))
    project = _service_project(dockerfile)
    declared = {canonicalize_name(Requirement(dep).name) for dep in project["dependencies"]}
    for wheel in CUDA_CARRYING:
        if wheel in declared:
            assert f"--prune {wheel}" in export, f"the export does not prune {wheel}"
    for extra in project.get("optional-dependencies", {}):
        assert f"--extra {extra}" in export, f"the export leaves out the {extra} extra"


def _declared(requirement: Requirement, extra: str | None) -> tuple:
    marker = str(requirement.marker) if requirement.marker else None
    if extra is not None:
        clause = f"extra == '{extra}'"
        marker = f"({marker}) and {clause}" if marker else clause
    return (
        canonicalize_name(requirement.name),
        frozenset(requirement.extras),
        SpecifierSet(str(requirement.specifier)),
        str(Marker(marker)) if marker else None,
    )


def _locked(entry: dict) -> tuple:
    marker = entry.get("marker")
    return (
        canonicalize_name(entry["name"]),
        frozenset(entry.get("extras", [])),
        SpecifierSet(entry.get("specifier", "")),
        str(Marker(marker)) if marker else None,
    )


def test_uv_lock_matches_every_workspace_pyproject() -> None:
    """The images install `uv export --frozen`, which trusts uv.lock completely.

    `uv pip install .` used to read pyproject.toml, so a dependency added there
    without `uv lock` still reached the image. The export only knows the lock,
    so a stale lock now builds green and the service fails at runtime with
    ImportError. Run `uv lock` after editing any pyproject.toml.
    """
    root = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text())
    locked = {canonicalize_name(pkg["name"]): pkg for pkg in lock["package"]}
    members = root["tool"]["uv"]["workspace"]["members"]
    assert members, "no workspace members found, so the comparison is vacuous"

    stale = []
    for member in members:
        project = tomllib.loads((REPO_ROOT / member / "pyproject.toml").read_text())["project"]
        declared = {_declared(Requirement(dep), None) for dep in project.get("dependencies", [])}
        for extra, deps in project.get("optional-dependencies", {}).items():
            declared |= {_declared(Requirement(dep), extra) for dep in deps}
        entry = locked.get(canonicalize_name(project["name"]))
        recorded = (
            {_locked(dep) for dep in entry.get("metadata", {}).get("requires-dist", [])}
            if entry
            else set()
        )
        if declared != recorded:
            stale.append(member)

    assert not stale, f"uv.lock is stale for {stale}; run `uv lock`"
