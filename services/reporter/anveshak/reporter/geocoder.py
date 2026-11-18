"""Geocoding helpers for the reporter service.

Coordinates come from anveshak.geo, the resolver every service shares:
geonamescache's bundled offline data plus the curated overlay.
AGENTS.md hardware independence: no ML model here.
"""

from __future__ import annotations

import re
from typing import Any

import structlog
from anveshak.geo import resolve_place

log = structlog.get_logger(__name__)

# Capitalised word / phrase pattern for candidate extraction
_CAPS_PATTERN = re.compile(r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+)*)\b")


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def geocode_locations(location_names: list[str]) -> dict[str, tuple[float, float]]:
    """Return {name: (lat, lon)} for each recognised location.

    Resolution is anveshak.geo's, shared with the analyst. Case-insensitive.
    Unknown locations are skipped with a debug line.
    """
    result: dict[str, tuple[float, float]] = {}
    for name in location_names:
        place = resolve_place(name.lower().strip())
        if place is None:
            log.debug("geocoder.unknown_location", name=name)
            continue
        result[name] = (place.latitude, place.longitude)
    return result


def build_geojson(locations: dict[str, tuple[float, float]]) -> dict[str, Any]:
    """Convert {name: (lat, lon)} to a GeoJSON FeatureCollection.

    GeoJSON coordinate order is [longitude, latitude] per RFC 7946.
    """
    features: list[dict[str, Any]] = []
    for name, (lat, lon) in locations.items():
        features.append(
            {
                "type": "Feature",
                "geometry": {
                    "type": "Point",
                    "coordinates": [lon, lat],  # [lon, lat] — GeoJSON spec
                },
                "properties": {"name": name},
            }
        )
    return {"type": "FeatureCollection", "features": features}


def extract_locations_from_text(text: str) -> list[str]:
    """Best-effort extraction of location names from free text.

    Strategy:
    1. Find all capitalised words/phrases via regex.
    2. Keep those anveshak.geo can resolve.

    This is a lightweight heuristic — not NER-quality, but sufficient as a
    fallback for LLM-synthesized locations not present in extracted_entities.
    """
    if not text:
        return []

    candidates = _CAPS_PATTERN.findall(text)
    found: list[str] = []
    seen: set[str] = set()

    for candidate in candidates:
        key = candidate.lower().strip()
        if key in seen:
            continue
        seen.add(key)
        if resolve_place(key) is not None:
            found.append(candidate)

    return found
