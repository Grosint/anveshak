"""Place names to coordinates: the one resolver every service uses.

The analyst geocodes entities into geocoded_locations, the reporter pins a
report's map, and the API's v1 location map pins a topic's places. Each kept
its own copy of these rules, and all three looked a name up as a city before
a country and found a country's capital by name across the world: Panama
was placed in Florida and Liberia in Costa Rica. One copy now holds them.

Rules, first match wins:

1. The curated overlay, infra/configs/geocoder/custom_locations.json (1.0).
2. A country, placed at its capital (0.7). A story naming Liberia means the
   country, never the town in Costa Rica. The capital is looked for among
   the country's own cities, by name or alternate name, and the most
   populous match wins: Brazil has a Brasília and a Brasília de Minas.
3. A city, the most populous of that name (0.9).

Callers pass a name they have already normalised: lowercased, aliases
applied. Normalisation differs between the services and stays with them.

geonamescache is an optional dependency of the SDK, held by the services
that geocode, so it is imported on first use rather than with this module.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any, Literal

import structlog

log = structlog.get_logger(__name__)

PlaceSource = Literal["custom_overlay", "geonamescache"]

OVERLAY_CONFIDENCE = 1.0
COUNTRY_CONFIDENCE = 0.7
CITY_CONFIDENCE = 0.9

# Countries news names otherwise than geonamescache does. Its "Palestinian
# Territory" left "Palestine" to Palestine, Texas.
_COUNTRY_ALIASES: dict[str, str] = {
    "palestine": "palestinian territory",
    "state of palestine": "palestinian territory",
    "türkiye": "turkey",
    "turkiye": "turkey",
    "czech republic": "czechia",
    "dr congo": "democratic republic of the congo",
    "drc": "democratic republic of the congo",
    "bosnia": "bosnia and herzegovina",
    "east timor": "timor leste",
    "timor-leste": "timor leste",
    "cape verde": "cabo verde",
    "swaziland": "eswatini",
    "burma": "myanmar",
    "côte d'ivoire": "ivory coast",
    "cote d'ivoire": "ivory coast",
    "vatican city": "vatican",
}

_OVERLAY_RELATIVE = Path("infra") / "configs" / "geocoder" / "custom_locations.json"


@dataclass(frozen=True)
class Place:
    """Where a name resolved to, by which rule, and how sure the rule is."""

    latitude: float
    longitude: float
    source: PlaceSource
    confidence: float


@dataclass(frozen=True)
class _Indices:
    overlay: Mapping[str, tuple[float, float]]
    countries: Mapping[str, Mapping[str, Any]]
    cities: Mapping[str, Mapping[str, Any]]


def resolve_place(name: str) -> Place | None:
    """Resolve an already normalised place name, or None when no rule knows it."""
    indices = _indices()
    if name in indices.overlay:
        lat, lon = indices.overlay[name]
        return Place(lat, lon, "custom_overlay", OVERLAY_CONFIDENCE)
    capital = indices.countries.get(_COUNTRY_ALIASES.get(name, name))
    if capital is not None:
        return _place(capital, COUNTRY_CONFIDENCE)
    city = indices.cities.get(name)
    if city is not None:
        return _place(city, CITY_CONFIDENCE)
    return None


def _place(city: Mapping[str, Any], confidence: float) -> Place:
    return Place(float(city["latitude"]), float(city["longitude"]), "geonamescache", confidence)


@cache
def _indices() -> _Indices:
    import geonamescache

    gc = geonamescache.GeonamesCache()
    cities: dict[str, Mapping[str, Any]] = {}
    cities_by_country: dict[str, list[Mapping[str, Any]]] = {}
    for city in gc.get_cities().values():
        key = city["name"].lower()
        if city.get("population", 0) > cities.get(key, {}).get("population", -1):
            cities[key] = city
        cities_by_country.setdefault(city["countrycode"], []).append(city)

    countries: dict[str, Mapping[str, Any]] = {}
    for country in gc.get_countries().values():
        capital = _capital_of(country, cities_by_country.get(country["iso"], []))
        if capital is None:
            log.info("geo.country_without_cities", country=country["name"])
            continue
        countries[country["name"].lower()] = capital

    return _Indices(overlay=_load_overlay(), countries=countries, cities=cities)


def _capital_of(
    country: Mapping[str, Any], cities: list[Mapping[str, Any]]
) -> Mapping[str, Any] | None:
    """The country's capital among its own cities, else its most populous city.

    By name across the world, Panama's "Panama City" was the one in Florida:
    geonamescache names Panama's capital "Panamá" and keeps "Panama City" as
    an alternate name. Several of a country's cities can carry the capital's
    name, so the most populous of them is taken.
    """
    capital = str(country.get("capital") or "").lower()
    named = [
        city
        for city in cities
        if capital
        and capital
        in (str(alias).lower() for alias in (city["name"], *(city.get("alternatenames") or ())))
    ]
    return max(named or cities, key=lambda city: city.get("population", 0), default=None)


def _load_overlay() -> dict[str, tuple[float, float]]:
    for path in _overlay_candidates():
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text())
            overlay = {
                str(name).lower(): (float(coords[0]), float(coords[1]))
                for name, coords in data.items()
            }
        except (OSError, ValueError, TypeError, IndexError) as exc:
            log.warning("geo.overlay_unreadable", path=str(path), error=str(exc))
            continue
        log.info("geo.overlay_loaded", count=len(overlay), path=str(path))
        return overlay
    log.warning(
        "geo.overlay_missing",
        reason="custom_locations.json not found; curated places resolve by name only",
    )
    return {}


def _overlay_candidates() -> list[Path]:
    # The repository root holds uv.lock; AGENTS.md and pyproject.toml also
    # appear in subdirectories, so neither marks the root.
    root = Path(__file__).resolve().parent
    while root != root.parent and not (root / "uv.lock").exists():
        root = root.parent
    return [
        Path("/app") / _OVERLAY_RELATIVE,
        Path("/workspace") / _OVERLAY_RELATIVE,
        root / _OVERLAY_RELATIVE,
    ]
