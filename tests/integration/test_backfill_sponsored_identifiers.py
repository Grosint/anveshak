"""Integration test: the sponsored-link backfill removes ad identifiers - issue #78.

The extractor now skips the ad widgets scraped in with article bodies, but
every row extracted before that still names the advertisers. The backfill
deletes the identifiers an item's ads carry and its story does not, and
recounts the identifier clusters those rows fed.

pytest.mark.integration - requires running PostgreSQL.
"""

from __future__ import annotations

import io
import json
import uuid
from datetime import UTC, datetime

import pytest

from scripts.backfill_sponsored_identifiers import backfill
from tests.conftest import LABELS_JSON, TEST_ORG_ID

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

AD = (
    "Elite Matrimony | [SponsoredSponsored Learn More]"
    '(https://www.elitematrimony.com/book-appointment-s "Find your perfect match")'
)
AD_URL = "elitematrimony.com/book-appointment-s"


async def _seed_item(db_pool, topic_id, source_id, text, entities) -> str:
    item_id = str(uuid.uuid4())
    now = datetime.now(UTC)
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO content_items (
                id, topic_id, source_id, org_id, raw_text, clean_text,
                content_hash, captured_at, labels, content_quality, quality_gate, quality_ruleset
            )
            VALUES ($1, $2, $3, $4, $5, $5, $6, $7, $8::jsonb, 'good', 'passed', 'test:fixture')
            """,
            item_id,
            topic_id,
            source_id,
            TEST_ORG_ID,
            text,
            f"sponsored-backfill-{item_id}",
            now,
            LABELS_JSON,
        )
        for entity_type, entity_text in entities:
            await conn.execute(
                """
                INSERT INTO extracted_entities (
                    id, content_item_id, entity_type, entity_text,
                    confidence, created_at, labels
                )
                VALUES ($1, $2, $3, $4, 0.9, $5, $6::jsonb)
                """,
                str(uuid.uuid4()),
                item_id,
                entity_type,
                entity_text,
                now,
                LABELS_JSON,
            )
    return item_id


async def _seed_identifier_cluster(db_pool, topic_id, value, members) -> str:
    """An identifier cluster as the Engine C loop leaves it, over (item, source) pairs."""
    cluster_id = str(uuid.uuid4())
    now = datetime.now(UTC)
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO identifier_clusters (
                id, topic_id, identifier_type, identifier_value,
                source_count, content_item_count, first_seen_at, last_seen_at, labels
            )
            VALUES ($1, $2, 'URL_DOMAIN', $3, $4, $5, $6, $6, $7::jsonb)
            """,
            cluster_id,
            topic_id,
            value,
            len({source for _, source in members}),
            len(members),
            now,
            LABELS_JSON,
        )
        for item_id, source_id in members:
            await conn.execute(
                "INSERT INTO identifier_cluster_items "
                "(identifier_cluster_id, content_item_id, source_id) VALUES ($1, $2, $3)",
                cluster_id,
                item_id,
                source_id,
            )
    return cluster_id


async def _entities(db_pool, item_id) -> set[tuple[str, str]]:
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT entity_type, entity_text FROM extracted_entities WHERE content_item_id = $1",
            item_id,
        )
    return {(r["entity_type"], r["entity_text"]) for r in rows}


class TestBackfillSponsoredIdentifiers:
    async def test_removes_ad_identifiers_and_keeps_the_story(
        self, db_pool, make_topic, make_source
    ):
        topic_id = await make_topic(name="Sponsored Backfill Test")
        publisher = await make_source(name="Publisher", platform="rss")
        other = await make_source(name="Other Publisher", platform="rss")

        ad_only = await _seed_item(
            db_pool,
            topic_id,
            publisher,
            "Pay fees to fees@okaxis.\n" + AD,
            [("URL_DOMAIN", AD_URL), ("UPI", "fees@okaxis"), ("ORG", "Elite Matrimony")],
        )
        named_in_story = await _seed_item(
            db_pool,
            topic_id,
            other,
            f"Police name https://www.elitematrimony.com/book-appointment-s in a fraud.\n{AD}",
            [("URL_DOMAIN", AD_URL)],
        )
        cluster_id = await _seed_identifier_cluster(
            db_pool, topic_id, AD_URL, [(ad_only, publisher), (named_in_story, other)]
        )

        archive = io.StringIO()
        async with db_pool.acquire() as conn:
            stats = await backfill(
                conn, dry_run=False, batch_size=1, archive=archive, topic_id=topic_id
            )

        assert stats.entities_deleted == 1
        archived = [json.loads(line) for line in archive.getvalue().splitlines()]
        assert [(r["content_item_id"], r["entity_type"], r["entity_text"]) for r in archived] == [
            (ad_only, "URL_DOMAIN", AD_URL)
        ]
        assert await _entities(db_pool, ad_only) == {
            ("UPI", "fees@okaxis"),
            ("ORG", "Elite Matrimony"),
        }
        assert await _entities(db_pool, named_in_story) == {("URL_DOMAIN", AD_URL)}

        async with db_pool.acquire() as conn:
            cluster = await conn.fetchrow(
                "SELECT source_count, content_item_count FROM identifier_clusters WHERE id = $1",
                cluster_id,
            )
        assert (cluster["source_count"], cluster["content_item_count"]) == (1, 1)

    async def test_drops_a_cluster_left_with_no_items(self, db_pool, make_topic, make_source):
        topic_id = await make_topic(name="Sponsored Backfill Test")
        publisher = await make_source(name="Publisher", platform="rss")
        item = await _seed_item(
            db_pool, topic_id, publisher, "Story.\n" + AD, [("URL_DOMAIN", AD_URL)]
        )
        cluster_id = await _seed_identifier_cluster(db_pool, topic_id, AD_URL, [(item, publisher)])

        async with db_pool.acquire() as conn:
            await backfill(conn, dry_run=False, batch_size=50, topic_id=topic_id)
            remaining = await conn.fetchval(
                "SELECT COUNT(*) FROM identifier_clusters WHERE id = $1", cluster_id
            )

        assert remaining == 0
        assert await _entities(db_pool, item) == set()

    async def test_dry_run_writes_nothing(self, db_pool, make_topic, make_source):
        topic_id = await make_topic(name="Sponsored Backfill Test")
        publisher = await make_source(name="Publisher", platform="rss")
        item = await _seed_item(
            db_pool, topic_id, publisher, "Story.\n" + AD, [("URL_DOMAIN", AD_URL)]
        )

        archive = io.StringIO()
        async with db_pool.acquire() as conn:
            stats = await backfill(
                conn, dry_run=True, batch_size=50, archive=archive, topic_id=topic_id
            )

        assert stats.entities_deleted == 1
        assert await _entities(db_pool, item) == {("URL_DOMAIN", AD_URL)}
        assert archive.getvalue() == ""

    async def test_leaves_a_post_on_a_social_platform_alone(self, db_pool, make_topic, make_source):
        """Anyone can write the ad markup into a post; there it is the author's link."""
        topic_id = await make_topic(name="Sponsored Backfill Test")
        channel = await make_source(name="Campaign Channel", platform="telegram")
        item = await _seed_item(
            db_pool, topic_id, channel, "Join us.\n" + AD, [("URL_DOMAIN", AD_URL)]
        )

        async with db_pool.acquire() as conn:
            stats = await backfill(conn, dry_run=False, batch_size=50, topic_id=topic_id)

        assert stats.entities_deleted == 0
        assert await _entities(db_pool, item) == {("URL_DOMAIN", AD_URL)}
