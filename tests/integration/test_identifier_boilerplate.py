"""Integration test: publisher boilerplate never leads Key Identifiers - issue #78.

A news site prints the same shop link, sponsored ad, or contact email on
every article page it serves. The extractor finds those on each page, so on a
topic fed by a large publisher they outrank every identifier an analyst could
act on. An identifier the same publisher source repeats across many of its
items is site chrome, and that source's mentions of it are dropped.

The rule is per source and per platform on purpose. A Telegram channel that
posts the same UPI ID on every message is running a campaign, not printing a
footer, and a payment identifier is never treated as chrome.

pytest.mark.integration - requires running PostgreSQL.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from tests.conftest import LABELS_JSON, TEST_ORG_ID

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

MIN_ITEMS = 10


async def _seed_item(
    db_pool,
    topic_id: str,
    source_id: str,
    identifiers: list[tuple[str, str]],
    cluster_id: str | None = None,
) -> str:
    item_id = str(uuid.uuid4())
    now = datetime.now(UTC)
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO content_items (
                id, topic_id, source_id, narrative_cluster_id, org_id,
                raw_text, clean_text, content_hash, captured_at, labels, content_quality, quality_gate, quality_ruleset
            )
            VALUES ($1, $2, $3, $4, $5, $6, $6, $7, $8, $9::jsonb, 'good', 'passed', 'test:fixture')
            """,
            item_id,
            topic_id,
            source_id,
            cluster_id,
            TEST_ORG_ID,
            f"article {item_id}",
            f"boilerplate-test-{item_id}",
            now,
            LABELS_JSON,
        )
        for entity_type, entity_text in identifiers:
            await conn.execute(
                """
                INSERT INTO extracted_entities (
                    id, content_item_id, entity_type, entity_text,
                    confidence, created_at, labels
                )
                VALUES ($1, $2, $3, $4, 1.0, $5, $6::jsonb)
                """,
                str(uuid.uuid4()),
                item_id,
                entity_type,
                entity_text,
                now,
                LABELS_JSON,
            )
    return item_id


async def _seed_cluster(db_pool, topic_id: str) -> str:
    cluster_id = str(uuid.uuid4())
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO narrative_clusters (
                id, topic_id, label, item_count, independent_source_count,
                created_at, updated_at, labels
            )
            VALUES ($1, $2, 'boilerplate cluster', 0, 0, NOW(), NOW(), $3::jsonb)
            """,
            cluster_id,
            topic_id,
            LABELS_JSON,
        )
    return cluster_id


async def _seed_topic(db_pool, make_topic, make_source, *, in_cluster: bool):
    """One publisher printing chrome on every page, one campaign channel.

    The publisher repeats a shop link, a contact email and a donation UPI on
    MIN_ITEMS articles, and names a genuine phone number on two of them. The
    Telegram channel repeats its UPI ID and handle on MIN_ITEMS posts, and
    also names the publisher's shop link once.
    """
    topic_id = await make_topic(name="Boilerplate Identifier Test")
    publisher = await make_source(name="Daily Publisher", platform="rss")
    channel = await make_source(name="Campaign Channel", platform="telegram")
    cluster_id = await _seed_cluster(db_pool, topic_id) if in_cluster else None

    for i in range(MIN_ITEMS):
        chrome = [
            ("URL_DOMAIN", "shopnow.publisher.example"),
            ("EMAIL", "feedback@publisher.example"),
            ("UPI", "publisherfund@okaxis"),
        ]
        if i < 2:
            chrome.append(("PHONE_IN", "9812345678"))
        await _seed_item(db_pool, topic_id, publisher, chrome, cluster_id)

    for i in range(MIN_ITEMS):
        posts = [("UPI", "campaign@okaxis"), ("TELEGRAM_HANDLE", "campaign_updates")]
        if i == 0:
            posts.append(("URL_DOMAIN", "shopnow.publisher.example"))
        await _seed_item(db_pool, topic_id, channel, posts, cluster_id)

    return topic_id, cluster_id, publisher, channel


def _by_value(rows: list[dict], value_key: str) -> dict[str, dict]:
    return {r[value_key]: r for r in rows}


class TestTopicKeyIdentifiers:
    async def test_publisher_chrome_drops_out_and_campaign_identifiers_stay(
        self, db_pool, make_topic, make_source
    ):
        from anveshak.api.db.provenance import get_topic_intelligence

        topic_id, _, _, _ = await _seed_topic(db_pool, make_topic, make_source, in_cluster=False)

        intel = await get_topic_intelligence(db_pool, topic_id, boilerplate_min_items=MIN_ITEMS)
        found = _by_value(intel["identifiers"], "identifier_value")

        assert "feedback@publisher.example" not in found
        # The channel's own mention of the shop link survives. Only the
        # publisher's repetition of it is chrome.
        assert found["shopnow.publisher.example"]["mention_count"] == 1
        assert found["shopnow.publisher.example"]["source_count"] == 1

        assert found["campaign@okaxis"]["mention_count"] == MIN_ITEMS
        assert found["campaign_updates"]["mention_count"] == MIN_ITEMS
        assert found["publisherfund@okaxis"]["mention_count"] == MIN_ITEMS
        assert found["9812345678"]["mention_count"] == 2

    async def test_repetition_below_the_threshold_is_not_chrome(
        self, db_pool, make_topic, make_source
    ):
        from anveshak.api.db.provenance import get_topic_intelligence

        topic_id, _, _, _ = await _seed_topic(db_pool, make_topic, make_source, in_cluster=False)

        intel = await get_topic_intelligence(db_pool, topic_id, boilerplate_min_items=MIN_ITEMS + 1)
        found = _by_value(intel["identifiers"], "identifier_value")

        assert found["feedback@publisher.example"]["mention_count"] == MIN_ITEMS
        assert found["shopnow.publisher.example"]["mention_count"] == MIN_ITEMS + 1


class TestClusterKeyIdentifiers:
    async def test_publisher_chrome_drops_out_of_a_cluster(self, db_pool, make_topic, make_source):
        from anveshak.api.db.provenance import get_cluster_provenance

        topic_id, cluster_id, _, _ = await _seed_topic(
            db_pool, make_topic, make_source, in_cluster=True
        )

        cluster = await get_cluster_provenance(
            db_pool, cluster_id, topic_id, boilerplate_min_items=MIN_ITEMS
        )
        assert cluster is not None
        found = _by_value(cluster["identifiers"], "entity_text")

        assert "feedback@publisher.example" not in found
        assert found["shopnow.publisher.example"]["mention_count"] == 1
        assert found["campaign@okaxis"]["mention_count"] == MIN_ITEMS
        assert found["publisherfund@okaxis"]["mention_count"] == MIN_ITEMS
        assert found["9812345678"]["mention_count"] == 2


class TestClusterFlowSharedIdentifiers:
    async def test_chrome_two_publishers_share_draws_no_edge(
        self, db_pool, make_topic, make_source
    ):
        """Two publishers carrying the same ad are not linked by it."""
        from anveshak.api.db.provenance import get_cluster_flow

        topic_id = await make_topic(name="Boilerplate Flow Test")
        cluster_id = await _seed_cluster(db_pool, topic_id)
        first = await make_source(name="Publisher One", platform="rss")
        second = await make_source(name="Publisher Two", platform="web")
        for source_id in (first, second):
            for _ in range(MIN_ITEMS):
                await _seed_item(
                    db_pool,
                    topic_id,
                    source_id,
                    [("URL_DOMAIN", "termlife.insurer.example")],
                    cluster_id,
                )

        flow = await get_cluster_flow(
            db_pool, cluster_id, topic_id, boilerplate_min_items=MIN_ITEMS
        )

        assert flow["shared_identifier_edges"] == []

    async def test_a_genuine_shared_identifier_still_draws_an_edge(
        self, db_pool, make_topic, make_source
    ):
        from anveshak.api.db.provenance import get_cluster_flow

        topic_id = await make_topic(name="Boilerplate Flow Test")
        cluster_id = await _seed_cluster(db_pool, topic_id)
        first = await make_source(name="Publisher One", platform="rss")
        second = await make_source(name="Campaign Channel", platform="telegram")
        for source_id in (first, second):
            await _seed_item(db_pool, topic_id, source_id, [("PHONE_IN", "9812345678")], cluster_id)

        flow = await get_cluster_flow(
            db_pool, cluster_id, topic_id, boilerplate_min_items=MIN_ITEMS
        )

        assert len(flow["shared_identifier_edges"]) == 1


class TestKeyIdentifierRanking:
    async def test_independent_sources_outrank_one_loud_source(
        self, db_pool, make_topic, make_source
    ):
        """A handle three sources carry leads one source's many repeats of another."""
        from anveshak.api.db.provenance import get_topic_intelligence

        topic_id = await make_topic(name="Key Identifier Ranking Test")
        loud = await make_source(name="Loud Channel", platform="telegram")
        for _ in range(8):
            await _seed_item(db_pool, topic_id, loud, [("TELEGRAM_HANDLE", "loud_account")])
        for name in ("One", "Two", "Three"):
            source_id = await make_source(name=name, platform="telegram")
            await _seed_item(db_pool, topic_id, source_id, [("TELEGRAM_HANDLE", "campaign_hub")])

        intel = await get_topic_intelligence(db_pool, topic_id, boilerplate_min_items=MIN_ITEMS)

        assert [r["identifier_value"] for r in intel["identifiers"]] == [
            "campaign_hub",
            "loud_account",
        ]
