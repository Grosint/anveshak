"""The workbench offers a health re-check exactly where the API can probe.

The Source Manager hides "Re-check now" for a platform the API refuses with
422, so the two lists must agree: a platform only the frontend lists shows a
button that always fails, and one only the API lists has no button at all.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.contract


def _repo_root() -> Path:
    """The directory holding pyproject.toml, found by walking up, not by index."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pyproject.toml").exists() and (parent / "frontend").is_dir():
            return parent
    raise RuntimeError(f"no repository root above {here}")


_DOMAIN_TS = _repo_root() / "frontend" / "src" / "lib" / "domain.ts"


def _frontend_probeable() -> set[str]:
    match = re.search(r"PROBEABLE_PLATFORMS = new Set\(\[([^\]]*)\]\)", _DOMAIN_TS.read_text())
    assert match, "PROBEABLE_PLATFORMS not found in frontend/src/lib/domain.ts"
    return set(re.findall(r"'([^']+)'", match.group(1)))


def test_the_frontend_offers_a_recheck_only_where_the_api_probes():
    from anveshak.api.routes.sources import _PROBES

    assert _frontend_probeable() == set(_PROBES)


def test_the_api_probes_only_what_the_scraper_also_probes():
    """The scraper's probe is the one that brings a down source back."""
    from anveshak.api.routes.sources import _PROBES
    from anveshak.scraper.health import PROBED_PLATFORMS

    assert set(_PROBES) <= set(PROBED_PLATFORMS)
