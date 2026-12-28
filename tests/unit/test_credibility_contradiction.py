"""Unit tests for contradiction-based credibility drop (criteria 7.2).

pytest.mark.unit -- no external dependencies, no DB, no network.
All DB calls mocked with AsyncMock.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from anveshak.analyst.credibility import run_contradiction_update

_MOD = "anveshak.analyst.credibility"


def _make_source_row(
    source_id: str = "src-1",
    source_name: str = "Unreliable Blog",
    credibility_score: float = 50.0,
    noise_count: int = 8,
    total_count: int = 10,
) -> dict:
    return {
        "source_id": source_id,
        "source_name": source_name,
        "credibility_score": credibility_score,
        "org_id": "org-unit-test",
        "noise_count": noise_count,
        "total_count": total_count,
    }


def _make_pool(source_rows: list[dict]) -> AsyncMock:
    """Build a mock pool that returns source_rows from SQL_CONTRADICTION_SOURCES."""
    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=source_rows)
    conn.execute = AsyncMock()

    tx = AsyncMock()
    tx.__aenter__ = AsyncMock(return_value=tx)
    tx.__aexit__ = AsyncMock(return_value=False)
    conn.transaction = MagicMock(return_value=tx)

    acq = AsyncMock()
    acq.__aenter__ = AsyncMock(return_value=conn)
    acq.__aexit__ = AsyncMock(return_value=False)

    pool = AsyncMock()
    pool.acquire = MagicMock(return_value=acq)
    return pool


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestContradictionDropsHighNoiseRatio:
    @pytest.mark.asyncio
    async def test_drops_high_noise_ratio(self):
        """8/10 noise ratio (0.8) >= 0.6 threshold → score reduced by 5.0."""
        row = _make_source_row(credibility_score=50.0, noise_count=8, total_count=10)
        pool = _make_pool([row])

        with (
            patch(f"{_MOD}.apply_credibility_drop") as mock_drop,
            patch(f"{_MOD}.settings") as mock_settings,
        ):
            mock_settings.credibility_contradiction_min_items = 5
            mock_settings.credibility_noise_ratio_threshold = 0.6
            mock_settings.credibility_contradiction_drop = 5.0
            mock_settings.credibility_min_auto_drop = 1.0

            updated = await run_contradiction_update(pool)

        assert updated == 1
        mock_drop.assert_awaited_once()
        drop_kwargs = mock_drop.call_args
        # new_score should be 50.0 - 5.0 = 45.0
        assert drop_kwargs.kwargs["new_score"] == 45.0
        assert drop_kwargs.kwargs["old_score"] == 50.0


@pytest.mark.unit
class TestContradictionSkipsBelowRatio:
    @pytest.mark.asyncio
    async def test_skips_below_ratio_threshold(self):
        """4/10 noise ratio (0.4) < 0.6 threshold → skip."""
        row = _make_source_row(noise_count=4, total_count=10)
        pool = _make_pool([row])

        with (
            patch(f"{_MOD}.apply_credibility_drop") as mock_drop,
            patch(f"{_MOD}.settings") as mock_settings,
        ):
            mock_settings.credibility_contradiction_min_items = 5
            mock_settings.credibility_noise_ratio_threshold = 0.6
            mock_settings.credibility_contradiction_drop = 5.0
            mock_settings.credibility_min_auto_drop = 1.0

            updated = await run_contradiction_update(pool)

        assert updated == 0
        mock_drop.assert_not_awaited()


@pytest.mark.unit
class TestContradictionSkipsMinDrop:
    @pytest.mark.asyncio
    async def test_skips_when_drop_below_min(self):
        """old_score 0.5, new would be 0.0 (clamped) → |0.5 - 0.0| = 0.5 > 1.0? No.
        Actually: old_score=0.5, drop=5.0 → new=0.0, |0.5-0.0|=0.5 < min_auto_drop=1.0 → skip.
        """
        row = _make_source_row(
            credibility_score=0.5,
            noise_count=9,
            total_count=10,
        )
        pool = _make_pool([row])

        with (
            patch(f"{_MOD}.apply_credibility_drop") as mock_drop,
            patch(f"{_MOD}.settings") as mock_settings,
        ):
            mock_settings.credibility_contradiction_min_items = 5
            mock_settings.credibility_noise_ratio_threshold = 0.6
            mock_settings.credibility_contradiction_drop = 5.0
            mock_settings.credibility_min_auto_drop = 1.0

            updated = await run_contradiction_update(pool)

        assert updated == 0
        mock_drop.assert_not_awaited()


@pytest.mark.unit
class TestContradictionDivisionByZero:
    @pytest.mark.asyncio
    async def test_division_by_zero_safe(self):
        """total_count=0 → noise_ratio=0.0 → skip (below threshold)."""
        row = _make_source_row(noise_count=0, total_count=0)
        pool = _make_pool([row])

        with (
            patch(f"{_MOD}.apply_credibility_drop") as mock_drop,
            patch(f"{_MOD}.settings") as mock_settings,
        ):
            mock_settings.credibility_contradiction_min_items = 5
            mock_settings.credibility_noise_ratio_threshold = 0.6
            mock_settings.credibility_contradiction_drop = 5.0
            mock_settings.credibility_min_auto_drop = 1.0

            # Must not raise ZeroDivisionError
            updated = await run_contradiction_update(pool)

        assert updated == 0
        mock_drop.assert_not_awaited()


@pytest.mark.unit
class TestContradictionClampsScore:
    @pytest.mark.asyncio
    async def test_clamps_score_to_zero(self):
        """Score 3.0 - drop 5.0 = -2.0 → clamped to 0.0 (never negative)."""
        row = _make_source_row(
            credibility_score=3.0,
            noise_count=9,
            total_count=10,
        )
        pool = _make_pool([row])

        with (
            patch(f"{_MOD}.apply_credibility_drop") as mock_drop,
            patch(f"{_MOD}.settings") as mock_settings,
        ):
            mock_settings.credibility_contradiction_min_items = 5
            mock_settings.credibility_noise_ratio_threshold = 0.6
            mock_settings.credibility_contradiction_drop = 5.0
            mock_settings.credibility_min_auto_drop = 1.0

            updated = await run_contradiction_update(pool)

        assert updated == 1
        mock_drop.assert_awaited_once()
        # new_score should be clamped to 0.0, not -2.0
        assert mock_drop.call_args.kwargs["new_score"] == 0.0


@pytest.mark.unit
class TestContradictionAuditLog:
    @pytest.mark.asyncio
    async def test_audit_log_written(self):
        """apply_credibility_drop called with correct source_id, old, new scores."""
        row = _make_source_row(
            source_id="src-audit",
            credibility_score=60.0,
            noise_count=7,
            total_count=10,
        )
        pool = _make_pool([row])

        with (
            patch(f"{_MOD}.apply_credibility_drop") as mock_drop,
            patch(f"{_MOD}.settings") as mock_settings,
        ):
            mock_settings.credibility_contradiction_min_items = 5
            mock_settings.credibility_noise_ratio_threshold = 0.6
            mock_settings.credibility_contradiction_drop = 5.0
            mock_settings.credibility_min_auto_drop = 1.0

            await run_contradiction_update(pool)

        mock_drop.assert_awaited_once()
        kwargs = mock_drop.call_args.kwargs
        assert kwargs["source_id"] == "src-audit"
        assert kwargs["old_score"] == 60.0
        assert kwargs["new_score"] == 55.0
        assert "reason" in kwargs
        assert (
            "noise ratio" in kwargs["reason"].lower() or "unclustered" in kwargs["reason"].lower()
        )


# ---------------------------------------------------------------------------
# Eligibility: only items clustering considered are judged
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestContradictionCountsOnlyClusteringEligibleItems:
    """An item clustering never saw cannot be held against its source.

    Clustering reads only embedded, fully translated, non-low_quality items
    that clear the topic relevance gate (SQL_UNCLUSTERED_EMBEDDINGS*). The
    contradiction pass must count the same set, or a general outlet followed
    for a narrow topic is penalised for every off-topic article it publishes.
    """

    def _sql(self) -> str:
        from anveshak.analyst.credibility import SQL_CONTRADICTION_SOURCES

        return " ".join(SQL_CONTRADICTION_SOURCES.split())

    def test_requires_an_embedding(self) -> None:
        assert "ci.embedding IS NOT NULL" in self._sql()

    def test_excludes_items_still_being_translated(self) -> None:
        assert "ci.translation_pending_from IS NULL" in self._sql()

    def test_excludes_low_quality_items(self) -> None:
        assert "ci.content_quality <> 'low_quality'" in self._sql()

    def test_applies_the_topic_relevance_gate_with_per_topic_override(self) -> None:
        sql = self._sql()
        assert "JOIN topics t ON t.id = m.topic_id" in sql
        assert "ci.topic_relevance_score >= COALESCE(t.topic_relevance_threshold, $4)" in sql

    def test_relevance_gate_matches_clustering_on_null_scores(self) -> None:
        """Clustering admits an item with no relevance score; so must this pass."""
        assert "ci.topic_relevance_score IS NULL OR" in self._sql()

    @pytest.mark.asyncio
    async def test_passes_global_relevance_threshold_as_fourth_argument(self) -> None:
        pool = _make_pool([])
        conn = pool.acquire.return_value.__aenter__.return_value

        with patch(f"{_MOD}.settings") as mock_settings:
            mock_settings.credibility_contradiction_min_items = 5
            mock_settings.topic_relevance_threshold = 0.42

            await run_contradiction_update(pool)

        args = conn.fetch.call_args.args
        assert len(args) == 5
        assert args[4] == 0.42

    @pytest.mark.asyncio
    async def test_reason_names_relevant_items(self) -> None:
        row = _make_source_row(noise_count=7, total_count=10)
        pool = _make_pool([row])

        with (
            patch(f"{_MOD}.apply_credibility_drop") as mock_drop,
            patch(f"{_MOD}.settings") as mock_settings,
        ):
            mock_settings.credibility_contradiction_min_items = 5
            mock_settings.credibility_noise_ratio_threshold = 0.6
            mock_settings.credibility_contradiction_drop = 5.0
            mock_settings.credibility_min_auto_drop = 1.0

            await run_contradiction_update(pool)

        assert "7/10 relevant items unclustered" in mock_drop.call_args.kwargs["reason"]


@pytest.mark.unit
def test_contradiction_and_clustering_share_one_eligibility_predicate() -> None:
    """The contradiction pass judges exactly the items clustering reads, in the same topic scope."""
    from anveshak.analyst import clustering
    from anveshak.analyst.credibility import SQL_CONTRADICTION_SOURCES

    assert (
        clustering.cluster_eligible_predicate("COALESCE(t.topic_relevance_threshold, $4)")
        in SQL_CONTRADICTION_SOURCES
    )
    assert (
        f"JOIN {clustering.SQL_TOPIC_MEMBERSHIP} m ON m.content_item_id = ci.id"
        in SQL_CONTRADICTION_SOURCES
    )
    assert clustering.SQL_TOPIC_MEMBERSHIP in clustering.topic_items_predicate("$1")
    for sql in (
        clustering.SQL_TOPIC_EMBEDDINGS,
        clustering.SQL_TOPIC_EMBEDDINGS_WINDOWED,
        clustering.SQL_UNCLUSTERED_EMBEDDINGS,
        clustering.SQL_UNCLUSTERED_EMBEDDINGS_WINDOWED,
    ):
        assert clustering.cluster_eligible_predicate("$2") in sql
        assert clustering.topic_items_predicate("$1") in sql
