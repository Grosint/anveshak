"""A cluster signal fires again only on evidence no earlier signal reported - issue #73.

The 24 hour window alone let each detector re-fire on unchanged evidence, so
one confirmation showed on the Situation timeline as several. Each detector
has a rule for what counts as new evidence of its kind; these pin them.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from anveshak.analyst.convergence import names_a_new_partner_cluster
from anveshak.analyst.manufactured import amplification_grew
from anveshak.analyst.mobilization import names_a_new_item
from anveshak.analyst.signal_engine import adds_an_independent_source, fire_signal
from anveshak.analyst.signal_writer import earlier_signal_evidence

pytestmark = pytest.mark.unit

NOW = datetime(2026, 7, 17, tzinfo=UTC)


class TestConvergence:
    def test_the_first_signal_fires(self):
        assert adds_an_independent_source(3, []) is True

    def test_the_same_count_does_not_refire(self):
        assert adds_an_independent_source(3, [{"independent_source_count": 3}]) is False

    def test_a_lower_count_does_not_refire(self):
        earlier = [{"independent_source_count": 5}, {"independent_source_count": 3}]
        assert adds_an_independent_source(4, earlier) is False

    def test_a_count_above_every_earlier_one_fires(self):
        earlier = [{"independent_source_count": 3}, {"independent_source_count": 5}]
        assert adds_an_independent_source(6, earlier) is True

    @pytest.mark.asyncio
    async def test_fire_signal_inserts_nothing_on_an_unchanged_count(self):
        conn = AsyncMock()
        conn.fetchrow.side_effect = [
            None,  # outside the 24h window
            {"evidence": [{"cluster_id": "c1", "independent_source_count": 3}]},
        ]

        assert await fire_signal(conn, "t1", "c1", "label", 3, NOW) is None
        conn.execute.assert_not_called()


class TestMobilization:
    def test_the_first_call_fires(self):
        assert names_a_new_item(["a", "b"], []) is True

    def test_the_same_items_do_not_refire(self):
        assert names_a_new_item(["a", "b"], [{"content_item_ids": ["b", "a"]}]) is False

    def test_items_named_across_earlier_calls_do_not_refire(self):
        earlier = [{"content_item_ids": ["a"]}, {"content_item_ids": ["b", "c"]}]
        assert names_a_new_item(["b", "a"], earlier) is False

    def test_one_new_item_fires(self):
        assert names_a_new_item(["a", "b", "c"], [{"content_item_ids": ["a", "b"]}]) is True


class TestManufactured:
    def test_the_first_signal_fires(self):
        assert amplification_grew(item_count=15, contributing_account_count=5, earlier=[]) is True

    def test_the_same_counts_do_not_refire(self):
        earlier = [{"item_count": 15, "account_count": 5}]
        assert (
            amplification_grew(item_count=15, contributing_account_count=5, earlier=earlier)
            is False
        )

    def test_more_items_fire(self):
        earlier = [{"item_count": 15, "account_count": 5}]
        assert (
            amplification_grew(item_count=20, contributing_account_count=5, earlier=earlier) is True
        )

    def test_more_accounts_fire(self):
        earlier = [{"item_count": 15, "account_count": 5}]
        assert (
            amplification_grew(item_count=15, contributing_account_count=6, earlier=earlier) is True
        )


class TestCrossTopic:
    def test_a_new_pair_fires(self):
        assert names_a_new_partner_cluster("b2", [{"cluster_b_id": "b1"}]) is True

    def test_the_same_pair_does_not_refire(self):
        assert names_a_new_partner_cluster("b1", [{"cluster_b_id": "b1"}]) is False


class TestEarlierSignalEvidence:
    @pytest.mark.asyncio
    async def test_decoded_evidence_is_read(self):
        conn = AsyncMock()
        conn.fetchrow.return_value = {"evidence": [{"independent_source_count": 3}]}

        assert await earlier_signal_evidence(conn, "c1", "t", NOW) == [
            {"independent_source_count": 3}
        ]

    @pytest.mark.asyncio
    async def test_evidence_as_text_is_read(self):
        """A pool without a jsonb codec returns the aggregate as text."""
        conn = AsyncMock()
        conn.fetchrow.return_value = {"evidence": json.dumps([{"content_item_ids": ["a"]}])}

        assert await earlier_signal_evidence(conn, "c1", "t", NOW) == [{"content_item_ids": ["a"]}]

    @pytest.mark.asyncio
    async def test_reads_only_up_to_the_reference_time(self):
        conn = AsyncMock()
        conn.fetchrow.return_value = {"evidence": []}

        await earlier_signal_evidence(conn, "c1", "mobilization_call", NOW)

        sql, *args = conn.fetchrow.call_args.args
        assert "created_at <= $3" in sql
        assert args == ["c1", "mobilization_call", NOW]
