"""The shared place resolver, anveshak.geo.

Each expected point is the place's own, to within a degree. The wrong answers
in the comments are what the per-service copies gave on 2026-11-18.
"""

from __future__ import annotations

import pytest
from anveshak.geo import resolve_place

pytestmark = pytest.mark.unit


def _near(name: str, lat: float, lon: float) -> None:
    place = resolve_place(name)
    assert place is not None, name
    assert abs(place.latitude - lat) < 1.0 and abs(place.longitude - lon) < 1.0, (name, place)


@pytest.mark.parametrize(
    ("name", "lat", "lon"),
    [
        ("panama", 8.99, -79.52),  # was Panama City, Florida
        ("liberia", 6.30, -10.80),  # was Liberia, Costa Rica
        ("jordan", 31.95, 35.93),  # was Jordan, Hong Kong
        ("mexico", 19.43, -99.13),  # was Mexico, Philippines
        ("lebanon", 33.89, 35.50),  # was Lebanon, United States
        ("pakistan", 33.72, 73.04),
        ("india", 28.61, 77.21),
    ],
)
def test_a_country_is_placed_at_its_own_capital(name, lat, lon):
    _near(name, lat, lon)
    place = resolve_place(name)
    assert place is not None and place.source == "geonamescache" and place.confidence == 0.7


@pytest.mark.parametrize(
    ("name", "lat", "lon"),
    [
        ("brazil", -15.78, -47.93),  # not Brasília de Minas
        ("costa rica", 9.93, -84.08),  # not the smaller San José
        ("nigeria", 9.06, 7.49),  # not Suleja
        ("united states", 38.90, -77.04),  # one of seven Washingtons
    ],
)
def test_the_most_populous_city_carrying_the_capitals_name_wins(name, lat, lon):
    _near(name, lat, lon)


@pytest.mark.parametrize(
    ("name", "lat", "lon"),
    [
        ("palestine", 31.9, 35.2),  # was Palestine, Texas
        ("türkiye", 39.92, 32.85),
        ("czech republic", 50.09, 14.42),
    ],
)
def test_a_country_named_otherwise_than_geonamescache_names_it(name, lat, lon):
    _near(name, lat, lon)


def test_a_city_that_is_not_a_country_is_its_most_populous_namesake():
    _near("monrovia", 6.30, -10.80)
    place = resolve_place("hyderabad")
    assert place is not None and place.confidence == 0.9
    assert abs(place.latitude - 17.38) < 1.0


def test_the_curated_overlay_comes_first():
    place = resolve_place("line of actual control")
    assert place is not None and place.source == "custom_overlay" and place.confidence == 1.0


def test_an_unknown_name_is_none():
    assert resolve_place("nonexistentxyz999") is None
