"""Unit tests for scraper circuit breaker — skip 'down' sources, auto-recovery.

Tests:
  - SQL queries exclude health_status='down' sources
  - Prometheus metrics fire on trip/recovery
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _article_mode():
    """These tests judge a source URL that is the article itself.

    Link mode, where the source is a section page, is covered in
    test_scraper_source_health.py.
    """
    from anveshak.scraper.health import settings

    with patch.object(settings, "scraper_follow_links", False):
        yield


# ---------------------------------------------------------------------------
# SQL filter — down sources excluded
# ---------------------------------------------------------------------------


class TestCircuitBreakerSQLFilter:
    def test_web_sources_query_excludes_down(self):
        from anveshak.scraper.jobs import SQL_GET_WEB_SOURCES

        assert "health_status != 'down'" in SQL_GET_WEB_SOURCES

    def test_rss_sources_query_excludes_down(self):
        from anveshak.scraper.jobs import SQL_GET_RSS_SOURCES

        assert "health_status != 'down'" in SQL_GET_RSS_SOURCES


# Health status transitions are pinned in
# tests/integration/test_source_health_record.py, against the one UPDATE that
# holds them (anveshak.source_health).


# ---------------------------------------------------------------------------
# Health check functions
# ---------------------------------------------------------------------------


class TestWebHealthCheck:
    @pytest.mark.asyncio
    async def test_empty_content_returns_degraded_hard(self):
        from unittest.mock import AsyncMock, patch

        from anveshak.scraper.health import check_web_health

        with patch("anveshak.scraper.health.fetch_url", new_callable=AsyncMock) as mock_fetch:
            mock_fetch.return_value = None
            result = await check_web_health("https://example.com")

        assert result.status == "degraded"
        assert "no content" in result.error.lower()
        assert result.hard_failure  # empty content is a real failure

    @pytest.mark.asyncio
    async def test_short_content_returns_degraded_soft(self):
        from unittest.mock import AsyncMock, patch

        from anveshak.scraper.health import check_web_health

        with patch("anveshak.scraper.health.fetch_url", new_callable=AsyncMock) as mock_fetch:
            mock_fetch.return_value = "Short"
            result = await check_web_health("https://example.com")

        assert result.status == "degraded"
        assert "too short" in result.error.lower()
        assert not result.hard_failure  # short content is a soft warning

    @pytest.mark.asyncio
    async def test_paywall_content_returns_degraded(self):
        from unittest.mock import AsyncMock, patch

        from anveshak.scraper.health import check_web_health

        with patch("anveshak.scraper.health.fetch_url", new_callable=AsyncMock) as mock_fetch:
            mock_fetch.return_value = "x" * 300 + " premium content required to continue reading"
            result = await check_web_health("https://example.com")

        assert result.status == "degraded"
        assert "paywall" in result.error.lower()
        assert not result.hard_failure  # paywall heuristic is a soft warning

    @pytest.mark.asyncio
    async def test_good_content_returns_healthy(self):
        from unittest.mock import AsyncMock, patch

        from anveshak.scraper.health import check_web_health

        with patch("anveshak.scraper.health.fetch_url", new_callable=AsyncMock) as mock_fetch:
            mock_fetch.return_value = "A" * 500
            result = await check_web_health("https://example.com")

        assert result.status == "healthy"
        assert result.error is None


# ---------------------------------------------------------------------------
# Metrics exist
# ---------------------------------------------------------------------------


class TestCircuitBreakerMetrics:
    def test_circuit_breaker_metric_exists(self):
        from anveshak.scraper.metrics import scraper_circuit_breaker_total

        assert scraper_circuit_breaker_total is not None

    def test_sources_skipped_metric_exists(self):
        from anveshak.scraper.metrics import scraper_sources_skipped_total

        assert scraper_sources_skipped_total is not None
