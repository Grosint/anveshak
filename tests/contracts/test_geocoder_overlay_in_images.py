"""Every image that geocodes ships the curated place overlay.

anveshak.geo resolves the overlay first: the LAC, Pangong Tso, Galwan and
the other curated defence places. An image without the file still starts,
and those places resolve by name or not at all. The reporter's image never
copied it, so every report's map lacked them, and the old reporter code said
so only at debug level. Found 2026-11-18.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.contract

_REPO = Path(__file__).resolve().parents[2]
_OVERLAY_COPY = re.compile(
    r"^COPY\s+infra/configs/geocoder/custom_locations\.json\s+"
    r"/workspace/infra/configs/geocoder/custom_locations\.json\s*$",
    re.M,
)


def _geocoding_services() -> list[str]:
    return sorted(
        pyproject.parent.name
        for pyproject in (_REPO / "services").glob("*/pyproject.toml")
        if "geonamescache" in pyproject.read_text(encoding="utf-8")
    )


def test_the_services_that_geocode_are_found():
    assert {"analyst", "api", "reporter"} <= set(_geocoding_services())


@pytest.mark.parametrize("service", _geocoding_services())
def test_the_image_copies_the_overlay(service):
    dockerfile = (_REPO / "services" / service / "Dockerfile").read_text(encoding="utf-8")
    assert _OVERLAY_COPY.search(dockerfile), (
        f"services/{service}/Dockerfile does not copy the geocoder overlay to "
        "/workspace/infra/configs/geocoder/custom_locations.json"
    )
