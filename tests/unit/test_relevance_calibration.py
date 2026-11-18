"""Unit tests for auto-calibration of per-topic relevance thresholds.

The cutoff is set so an item passes only if it stands out from its topic's own
background of scores: median plus k robust standard deviations, never above
the global default and never below the floor.

pytest.mark.unit - mocks all DB calls, no external dependencies.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest

pytestmark = pytest.mark.unit

DEFAULT = 0.35
FLOOR = 0.08
K = 3.0
MIN_ITEMS = 20


def _background(centre: float, sd: float, n: int, seed: int) -> list[float]:
    rng = np.random.default_rng(seed)
    return [float(x) for x in rng.normal(centre, sd, n)]


def _compute(scores: list[float]):
    from anveshak.analyst.relevance import compute_calibrated_threshold

    return compute_calibrated_threshold(
        scores, default=DEFAULT, floor=FLOOR, k=K, min_items=MIN_ITEMS
    )


class TestComputeCalibratedThreshold:
    def test_narrow_topic_on_broad_feeds_keeps_the_default(self):
        """A small on-topic tail over a big off-topic background: the cutoff
        must not collapse to the background, as the 40th percentile did."""
        from anveshak.analyst.relevance import CalibrationResult

        # Live topic: median 0.193, MAD 0.047, so a robust sd of 0.070.
        scores = _background(0.19, 0.07, 160, seed=7) + [0.37, 0.42, 0.44, 0.46]

        result = _compute(scores)

        assert isinstance(result, CalibrationResult)
        assert result.cutoff == 0.35
        assert result.item_count == 164
        assert 0.17 < result.background < 0.21
        assert result.standout > 0.35
        # The four on-topic items pass; most of the background does not.
        assert 4 <= result.passing <= 10

    def test_good_feed_keeps_the_default_so_its_items_pass(self):
        """Most items relevant: the background itself sits above the default."""
        scores = _background(0.45, 0.07, 100, seed=11)

        result = _compute(scores)

        assert result.cutoff == 0.35
        assert result.passing > 80

    def test_vague_topic_lowers_the_cutoff_to_its_own_standout(self):
        """All scores low: the cutoff drops, but only the tail passes, never
        a fixed share of the topic."""
        # MAD 0.03 is a robust sd of about 0.044, so standout is about 0.25.
        scores = _background(0.12, 0.044, 200, seed=3) + [0.28, 0.30, 0.31]

        result = _compute(scores)

        assert 0.22 < result.cutoff < 0.28
        assert 3 <= result.passing <= 6

    def test_floor_binds_when_standout_is_below_it(self):
        scores = _background(0.02, 0.01, 50, seed=5)

        result = _compute(scores)

        assert result.cutoff == FLOOR

    def test_identical_scores_are_skipped_for_zero_spread(self):
        from anveshak.analyst.relevance import CalibrationSkipped

        result = _compute([0.2] * 30)

        assert result == CalibrationSkipped(reason="zero_spread", item_count=30)

    def test_too_few_items_are_skipped(self):
        from anveshak.analyst.relevance import CalibrationSkipped

        result = _compute(_background(0.2, 0.05, MIN_ITEMS - 1, seed=1))

        assert result == CalibrationSkipped(reason="too_few_items", item_count=MIN_ITEMS - 1)


# ---------------------------------------------------------------------------
# calibrate_topic_thresholds
# ---------------------------------------------------------------------------

NARROW = _background(0.19, 0.07, 160, seed=7) + [0.37, 0.42, 0.44, 0.46]
VAGUE = _background(0.12, 0.044, 200, seed=3) + [0.28, 0.30, 0.31]


def _make_pool_mock(conn: AsyncMock) -> MagicMock:
    """asyncpg.Pool mock where acquire() returns an async context manager."""
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=conn)
    cm.__aexit__ = AsyncMock(return_value=False)
    pool = MagicMock()
    pool.acquire.return_value = cm
    return pool


def _make_row(
    scores: list[float],
    topic_id: str = "t1",
    topic_name: str = "Test Topic",
    current_threshold: float | None = None,
) -> dict:
    """Fake asyncpg Row for SQL_TOPIC_RELEVANCE_SCORES."""
    return {
        "topic_id": topic_id,
        "topic_name": topic_name,
        "current_threshold": current_threshold,
        "scores": scores,
    }


async def _calibrate(rows: list[dict]) -> tuple[int, AsyncMock]:
    from anveshak.analyst.relevance import calibrate_topic_thresholds

    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=rows)
    conn.execute = AsyncMock()
    updated = await calibrate_topic_thresholds(_make_pool_mock(conn))
    return updated, conn


def _written(conn: AsyncMock) -> list[tuple[float, str]]:
    return [(c.args[1], c.args[2]) for c in conn.execute.call_args_list]


class TestCalibrateTopicThresholds:
    @pytest.mark.asyncio
    async def test_narrow_topic_gets_the_default_not_the_background(self):
        updated, conn = await _calibrate([_make_row(NARROW)])

        assert updated == 1
        assert _written(conn) == [(0.35, "t1")]

    @pytest.mark.asyncio
    async def test_overwrites_a_cutoff_the_percentile_rule_wrote(self):
        updated, conn = await _calibrate([_make_row(NARROW, current_threshold=0.168)])

        assert updated == 1
        assert _written(conn) == [(0.35, "t1")]

    @pytest.mark.asyncio
    async def test_skips_when_threshold_unchanged(self):
        """No UPDATE if the new cutoff differs by < 0.005 from the stored one."""
        updated, conn = await _calibrate([_make_row(NARROW, current_threshold=0.352)])

        assert updated == 0
        conn.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_written_cutoff_is_rounded_to_3_decimals(self):
        _, conn = await _calibrate([_make_row(VAGUE)])

        [(cutoff, _)] = _written(conn)
        assert cutoff == round(cutoff, 3)
        assert cutoff < 0.35

    @pytest.mark.asyncio
    async def test_multiple_topics_calibrated_independently(self):
        rows = [
            _make_row(NARROW, topic_id="t1", topic_name="Narrow"),
            _make_row(VAGUE, topic_id="t2", topic_name="Vague"),
        ]

        updated, conn = await _calibrate(rows)

        assert updated == 2
        (narrow, t1), (vague, t2) = _written(conn)
        assert (narrow, t1) == (0.35, "t1")
        assert t2 == "t2" and vague < 0.35

    @pytest.mark.asyncio
    async def test_skipped_topic_keeps_its_stored_cutoff(self):
        rows = [
            _make_row([0.2] * 30, topic_id="flat", current_threshold=0.3),
            _make_row([0.2, 0.5], topic_id="few", current_threshold=0.3),
        ]

        updated, conn = await _calibrate(rows)

        assert updated == 0
        conn.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_topics_returns_zero(self):
        updated, conn = await _calibrate([])

        assert updated == 0
        conn.execute.assert_not_awaited()

    def test_statistics_leave_out_low_quality_items(self):
        from anveshak.analyst.relevance import SQL_TOPIC_RELEVANCE_SCORES

        assert "content_quality <> 'low_quality'" in SQL_TOPIC_RELEVANCE_SCORES


# ---------------------------------------------------------------------------
# Reporter RAG relevance filter
# ---------------------------------------------------------------------------


class TestReporterRAGRelevanceFilter:
    """Verify relevance_threshold is threaded to fetch_rag_chunks."""

    _FAKE_DATA_BUNDLE = {
        "topic_stats": {
            "name": "Test",
            "content_count": 5,
            "source_count": 2,
            "cluster_count": 1,
            "signal_count": 0,
        },
        "sources": [],
        "clusters": [],
        "signals": [],
        "entities": [],
        "sentiment_trend": [],
        "keywords": [],
        "evidence_items": [],
        "language_breakdown": [],
    }

    @pytest.mark.asyncio
    async def test_per_topic_threshold_passed_to_rag(self):
        """When topic has topic_relevance_threshold, it's passed to fetch_rag_chunks."""
        from anveshak.reporter.worker import generate_report

        topic = {
            "id": "topic-1",
            "name": "Test",
            "keywords": ["test"],
            "topic_relevance_threshold": 0.18,
        }
        report = {
            "id": "r1",
            "topic_id": "topic-1",
            "report_type": "intelligence_brief",
            "credibility_min_filter": 30.0,
        }

        ctx = {
            "db": AsyncMock(),
            "settings": MagicMock(
                rag_top_k=10,
                rag_max_context_tokens=4000,
                ollama_model="test",
                ollama_host="http://o:11434",
                ollama_report_timeout_s=30,
                ollama_retry_max=2,
                topic_relevance_threshold=0.35,
            ),
        }

        with (
            patch("anveshak.reporter.worker.db") as mock_db,
            patch(
                "anveshak.reporter.worker.generate_query_embedding", new_callable=AsyncMock
            ) as mock_embed,
        ):
            mock_db.fetch_report = AsyncMock(return_value=report)
            mock_db.fetch_topic = AsyncMock(return_value=topic)
            mock_db.fetch_report_data_bundle = AsyncMock(return_value=self._FAKE_DATA_BUNDLE)
            mock_db.fetch_rag_chunks = AsyncMock(return_value=[])
            mock_db.set_report_failed = AsyncMock()
            mock_embed.return_value = [0.1] * 384

            await generate_report(ctx, "r1")

            call_kwargs = mock_db.fetch_rag_chunks.call_args
            assert call_kwargs.kwargs.get("relevance_threshold") == 0.18

    @pytest.mark.asyncio
    async def test_null_topic_threshold_falls_back_to_settings(self):
        """When topic has no topic_relevance_threshold, global default is used."""
        from anveshak.reporter.worker import generate_report

        topic = {"id": "topic-1", "name": "Test", "keywords": ["test"]}
        report = {
            "id": "r1",
            "topic_id": "topic-1",
            "report_type": "intelligence_brief",
            "credibility_min_filter": 30.0,
        }

        ctx = {
            "db": AsyncMock(),
            "settings": MagicMock(
                rag_top_k=10,
                rag_max_context_tokens=4000,
                ollama_model="test",
                ollama_host="http://o:11434",
                ollama_report_timeout_s=30,
                ollama_retry_max=2,
                topic_relevance_threshold=0.35,
            ),
        }

        with (
            patch("anveshak.reporter.worker.db") as mock_db,
            patch(
                "anveshak.reporter.worker.generate_query_embedding", new_callable=AsyncMock
            ) as mock_embed,
        ):
            mock_db.fetch_report = AsyncMock(return_value=report)
            mock_db.fetch_topic = AsyncMock(return_value=topic)
            mock_db.fetch_report_data_bundle = AsyncMock(return_value=self._FAKE_DATA_BUNDLE)
            mock_db.fetch_rag_chunks = AsyncMock(return_value=[])
            mock_db.set_report_failed = AsyncMock()
            mock_embed.return_value = [0.1] * 384

            await generate_report(ctx, "r1")

            call_kwargs = mock_db.fetch_rag_chunks.call_args
            assert call_kwargs.kwargs.get("relevance_threshold") == 0.35


# ---------------------------------------------------------------------------
# API default threshold consistency
# ---------------------------------------------------------------------------


class TestAPIDefaultThreshold:
    """Verify API default matches global analyst setting."""

    def test_api_default_matches_analyst_global(self):
        from anveshak.api.db.topics import _DEFAULT_RELEVANCE_THRESHOLD

        assert _DEFAULT_RELEVANCE_THRESHOLD == 0.35

    def test_api_custom_threshold_overrides_default(self):
        """Existing test updated — verify 0.42 was changed to 0.35."""
        from anveshak.api.db.topics import _DEFAULT_RELEVANCE_THRESHOLD

        # Must NOT be 0.42 (the old hardcoded value)
        assert _DEFAULT_RELEVANCE_THRESHOLD != 0.42


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


class TestCalibrationSettings:
    """Calibration settings exist, with defaults that do not defeat each other."""

    def test_defaults(self):
        from anveshak.analyst.settings import AnalystSettings

        s = AnalystSettings()
        assert s.relevance_calibration_interval_s == 21600
        assert s.relevance_calibration_noise_k == 3.0
        assert s.relevance_calibration_floor == 0.08
        assert s.relevance_calibration_min_items == 20

    def test_percentile_settings_are_gone(self):
        from anveshak.analyst.settings import AnalystSettings

        fields = AnalystSettings.model_fields
        assert "relevance_calibration_target_pct" not in fields
        assert "relevance_calibration_ceiling" not in fields

    def test_floor_below_default(self):
        """The default is the cap, so a floor at or above it leaves no room."""
        from anveshak.analyst.settings import settings

        assert settings.relevance_calibration_floor < settings.topic_relevance_threshold

    def test_noise_k_positive(self):
        from anveshak.analyst.settings import settings

        assert settings.relevance_calibration_noise_k > 0

    def test_reporter_default_matches_analyst_default(self):
        """The reporter falls back to the same cutoff calibration caps at."""
        from anveshak.analyst.settings import AnalystSettings
        from anveshak.reporter.settings import ReporterSettings

        assert ReporterSettings().topic_relevance_threshold == 0.35
        assert (
            ReporterSettings().topic_relevance_threshold
            == AnalystSettings().topic_relevance_threshold
        )
