"""Unit tests for Redis geocode cache.

pytest.mark.unit — mocked Redis, no real connection.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _make_redis():
    return AsyncMock()


class TestGeocodeCache:
    """Redis cache for geocoded coordinates - expires, fail-open."""

    async def test_cache_hit_returns_dict(self):
        from anveshak.analyst.geocoding_cache import geocode_cache_get

        redis = _make_redis()
        redis.getex.return_value = (
            '{"lat": 19.07, "lon": 72.88, "src": "geonamescache", "conf": 0.9}'
        )
        result = await geocode_cache_get(redis, "mumbai", "GPE")
        assert result is not None
        assert result["lat"] == 19.07
        redis.getex.assert_awaited_once()

    async def test_cache_hit_slides_the_ttl(self):
        """A hit refreshes the TTL, which also bounds keys written before the TTL existed."""
        from anveshak.analyst.geocoding_cache import geocode_cache_get
        from anveshak.analyst.settings import settings

        redis = _make_redis()
        redis.getex.return_value = (
            '{"lat": 19.07, "lon": 72.88, "src": "geonamescache", "conf": 0.9}'
        )
        await geocode_cache_get(redis, "mumbai", "GPE")
        assert redis.getex.call_args.kwargs["ex"] == settings.geocode_cache_ttl_s

    async def test_cache_miss_returns_none(self):
        from anveshak.analyst.geocoding_cache import geocode_cache_get

        redis = _make_redis()
        redis.getex.return_value = None
        result = await geocode_cache_get(redis, "nonexistent", "GPE")
        assert result is None

    async def test_cache_set_expires(self):
        """Redis runs noeviction, so the cache key must carry its own TTL."""
        from anveshak.analyst.geocoding_cache import geocode_cache_set
        from anveshak.analyst.settings import settings

        redis = _make_redis()
        await geocode_cache_set(
            redis,
            "mumbai",
            "GPE",
            lat=19.07,
            lon=72.88,
            source="geonamescache",
            confidence=0.9,
        )
        redis.set.assert_awaited_once()
        assert redis.set.call_args.kwargs["ex"] == settings.geocode_cache_ttl_s

    async def test_cache_get_fail_open_on_redis_error(self):
        """Redis errors must not crash the pipeline."""
        from anveshak.analyst.geocoding_cache import geocode_cache_get

        redis = _make_redis()
        redis.getex.side_effect = ConnectionError("Redis down")
        result = await geocode_cache_get(redis, "mumbai", "GPE")
        assert result is None  # fail-open, not exception

    async def test_cache_set_fail_open_on_redis_error(self):
        from anveshak.analyst.geocoding_cache import geocode_cache_set

        redis = _make_redis()
        redis.set.side_effect = ConnectionError("Redis down")
        # Should not raise
        await geocode_cache_set(
            redis,
            "mumbai",
            "GPE",
            lat=19.07,
            lon=72.88,
            source="geonamescache",
            confidence=0.9,
        )

    async def test_cache_key_format(self):
        from anveshak.analyst.geocoding_cache import _cache_key

        key = _cache_key("mumbai", "GPE")
        # v1 answers put a country in a namesake town; they must not be read.
        assert key == "anveshak:geocode:v2:GPE:mumbai"
        assert "geocode:" in key
        assert "mumbai" in key
        assert "GPE" in key

    async def test_cache_invalidate(self):
        from anveshak.analyst.geocoding_cache import geocode_cache_invalidate

        redis = _make_redis()
        await geocode_cache_invalidate(redis, "mumbai", "GPE")
        redis.delete.assert_awaited_once()
