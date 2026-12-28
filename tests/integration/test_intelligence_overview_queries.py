"""Integration test: the topic Intelligence overview stays index-backed - issue #83.

The Intelligence tab took about 15s on a topic with 40k items, because its
identifier and location queries read most of a 6 million row
extracted_entities table from disk. Each query now has a partial index that
answers it without visiting the table:

  idx_entities_identifier_types  (entity_type, entity_text) INCLUDE (content_item_id)
  idx_entities_location_text     (LOWER(entity_text), content_item_id) INCLUDE (entity_text)

A partial index serves a query only while the query's type list is covered by
the index predicate. Adding a type to IDENTIFIER_TYPES without a migration
silently turns the index off again, which is how AIRCRAFT_ID caused #83. The
plan tests here fail when that happens.

The plan tests disable sequential and bitmap scans, so the planner reads the
table through an index even though the test table is tiny. It would
otherwise pick a sequential scan and say nothing about the index. Of the
indexes left, the covering partial index is the cheapest whenever it applies,
so the plan names it exactly when the query's types fall inside its predicate.

pytest.mark.integration - requires running PostgreSQL.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime

import pytest

from tests.conftest import TEST_LABELS, TEST_ORG_ID

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

# enable_indexscan stays on: in PostgreSQL 16 it gates index-only scans too.
_NO_TABLE_SCANS = (
    "SET LOCAL enable_seqscan = off",
    "SET LOCAL enable_bitmapscan = off",
)


async def _plan(db_pool, sql: str, *args: object) -> str:
    async with db_pool.acquire() as conn:
        # An index-only scan is only cheaper than a plain index scan for pages
        # the visibility map marks all-visible. The test table churns, so
        # without this the planner picks between them on noise.
        await conn.execute("VACUUM (ANALYZE) extracted_entities")
        async with conn.transaction():
            for setting in _NO_TABLE_SCANS:
                await conn.execute(setting)
            rows = await conn.fetch(f"EXPLAIN {sql}", *args)
    return "\n".join(r[0] for r in rows)


async def _seed_item(
    db_pool,
    topic_id: str,
    source_id: str,
    entities: list[tuple[str, str]],
) -> str:
    item_id = str(uuid.uuid4())
    now = datetime.now(UTC)
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO content_items (
                id, topic_id, source_id, org_id,
                raw_text, clean_text, content_hash, captured_at, labels, content_quality, quality_gate, quality_ruleset
            )
            VALUES ($1, $2, $3, $4, $5, $5, $6, $7, $8::jsonb, 'good', 'passed', 'test:fixture')
            """,
            item_id,
            topic_id,
            source_id,
            TEST_ORG_ID,
            f"location test {item_id}",
            f"location-test-{item_id}",
            now,
            TEST_LABELS,
        )
        for entity_type, entity_text in entities:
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
                TEST_LABELS,
            )
    return item_id


@pytest.fixture
async def make_geocoded(db_pool):
    """geocoded_locations is global, so rows made here are removed by name."""
    created: list[str] = []

    async def _factory(
        name: str,
        entity_type: str,
        latitude: float,
        longitude: float,
        source: str = "geonamescache",
    ) -> None:
        async with db_pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO geocoded_locations (
                    entity_text_normalized, entity_type, latitude, longitude,
                    geocode_confidence, geocode_source, labels
                )
                VALUES ($1, $2, $3, $4, 0.9, $5, $6::jsonb)
                """,
                name,
                entity_type,
                latitude,
                longitude,
                source,
                TEST_LABELS,
            )
        created.append(name)

    yield _factory

    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM geocoded_locations WHERE entity_text_normalized = ANY($1::text[])",
            created,
        )


def _in_list(types: tuple[str, ...]) -> str:
    return ", ".join(f"'{t}'" for t in types)


class TestLiveIndexPredicates:
    """What the running database holds, read from the catalogue, so a
    deployment that missed a migration fails here rather than going slow."""

    @staticmethod
    async def _index(db_pool, name: str) -> tuple[str, set[str]]:
        async with db_pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT pg_get_indexdef(i.indexrelid) AS indexdef,
                       pg_get_expr(i.indpred, i.indrelid) AS predicate
                FROM pg_index i
                JOIN pg_class c ON c.oid = i.indexrelid
                WHERE c.relname = $1 AND i.indisvalid
                """,
                name,
            )
        assert row is not None, f"{name} is missing or invalid. Run: make migrate-all"
        return row["indexdef"], set(re.findall(r"'([A-Z0-9_]+)'::text", row["predicate"]))

    async def test_identifier_index_covers_identifier_types(self, db_pool):
        from anveshak.api.db.identifiers import IDENTIFIER_TYPES

        indexdef, types = await self._index(db_pool, "idx_entities_identifier_types")

        assert types == set(IDENTIFIER_TYPES)
        assert "INCLUDE (content_item_id)" in indexdef

    async def test_location_index_covers_location_types(self, db_pool):
        from anveshak.api.db.provenance import LOCATION_ENTITY_TYPES

        indexdef, types = await self._index(db_pool, "idx_entities_location_text")

        assert types == set(LOCATION_ENTITY_TYPES)
        assert "lower(entity_text), content_item_id" in indexdef
        assert "INCLUDE (entity_text)" in indexdef


@pytest.fixture
async def entity_mix(db_pool, make_topic, make_source) -> None:
    """A few thousand entities in roughly the proportions a real topic has:
    mostly organisations, people and numbers, a tenth places, and a few
    identifiers. On an empty table every index costs the same to the
    planner, and the plan says nothing."""
    topic_id = await make_topic(name="Overview Plan Test")
    source_id = await make_source(name="Plan Source")
    kinds = ["ORG"] * 4 + ["PERSON"] * 3 + ["CARDINAL"] * 2 + ["GPE"]
    for item in range(40):
        entities = [(kind, f"{kind.lower()}-{n % 25}") for n, kind in enumerate(kinds * 6)]
        entities.append(("EMAIL", f"desk{item % 3}@example.org"))
        await _seed_item(db_pool, topic_id, source_id, entities)


class TestOverviewPlans:
    """Each test plans the exact read the overview query makes on
    extracted_entities, on its own. Planned whole, the query starts from the
    topic's content_items whenever the test topic is small, and the plan then
    says nothing about whether the index could serve it."""

    @pytest.mark.usefixtures("entity_mix")
    async def test_identifier_types_are_read_from_the_identifier_index(self, db_pool):
        from anveshak.api.db.identifiers import IDENTIFIER_TYPES

        plan = await _plan(
            db_pool,
            "SELECT ee.entity_type, ee.entity_text, ee.content_item_id "
            "FROM extracted_entities ee "
            f"WHERE ee.entity_type IN ({_in_list(IDENTIFIER_TYPES)})",
        )

        assert "Index Only Scan using idx_entities_identifier_types" in plan, plan

    @pytest.mark.usefixtures("entity_mix")
    async def test_location_mentions_are_read_from_the_location_index(self, db_pool):
        from anveshak.api.db.provenance import LOCATION_ENTITY_TYPES

        plan = await _plan(
            db_pool,
            "SELECT DISTINCT ee.content_item_id FROM extracted_entities ee "
            "WHERE LOWER(ee.entity_text) = LOWER($1) "
            f"AND ee.entity_type IN ({_in_list(LOCATION_ENTITY_TYPES)})",
            "gpe-9",
        )

        assert "Index Only Scan using idx_entities_location_text" in plan, plan


class TestOverviewLocations:
    async def test_counts_each_item_once_per_place_within_the_topic(
        self, db_pool, make_topic, make_source, make_geocoded
    ):
        from anveshak.api.db.provenance import get_topic_intelligence

        suffix = uuid.uuid4().hex[:8]
        delhi, pune, atlantis = f"delhi-{suffix}", f"pune-{suffix}", f"atlantis-{suffix}"
        # One place geocoded under two entity types is still one place.
        await make_geocoded(delhi, "GPE", 28.61, 77.21)
        await make_geocoded(delhi, "LOC", 28.61, 77.21)
        await make_geocoded(pune, "GPE", 18.52, 73.86)
        # The backfill records names it could not resolve at 0,0.
        await make_geocoded(atlantis, "GPE", 0.0, 0.0, source="unresolved")

        topic_id = await make_topic(name="Overview Locations Test")
        other_topic = await make_topic(name="Overview Locations Other Topic")
        source_id = await make_source(name="Location Source")

        # A re-analysed item carries the same entity more than once.
        await _seed_item(
            db_pool,
            topic_id,
            source_id,
            [("GPE", delhi.title()), ("GPE", delhi.upper()), ("LOC", delhi), ("GPE", atlantis)],
        )
        await _seed_item(db_pool, topic_id, source_id, [("FAC", delhi), ("GPE", pune)])
        await _seed_item(db_pool, topic_id, source_id, [("LOC", pune)])
        # The place name as an organisation is not a mention of the place.
        await _seed_item(db_pool, topic_id, source_id, [("ORG", pune)])
        await _seed_item(db_pool, other_topic, source_id, [("GPE", delhi)])

        intel = await get_topic_intelligence(db_pool, topic_id, boilerplate_min_items=10)
        found = {
            loc["location_name"]: loc
            for loc in intel["locations"]
            if loc["location_name"].endswith(suffix)
        }

        assert set(found) == {delhi, pune}
        assert found[delhi]["content_count"] == 2
        assert found[pune]["content_count"] == 2
        assert (found[delhi]["latitude"], found[delhi]["longitude"]) == (28.61, 77.21)

    async def test_a_place_is_named_as_the_articles_write_it(
        self, db_pool, make_topic, make_source, make_geocoded
    ):
        """The geocoder keys a place by its lowercased name, and the overview
        showed that key: khasab, panama. It shows the commonest written form."""
        from anveshak.api.db.provenance import get_topic_intelligence

        suffix = uuid.uuid4().hex[:8]
        key = f"khasab-{suffix}"
        await make_geocoded(key, "GPE", 26.18, 56.25)
        topic_id = await make_topic(name="Overview Locations Casing Test")
        source_id = await make_source(name="Casing Source")
        written = f"Khasab-{suffix}"
        await _seed_item(db_pool, topic_id, source_id, [("GPE", written)])
        await _seed_item(db_pool, topic_id, source_id, [("GPE", written)])
        await _seed_item(db_pool, topic_id, source_id, [("LOC", key.upper())])

        intel = await get_topic_intelligence(db_pool, topic_id, boilerplate_min_items=10)

        names = [loc["location_name"] for loc in intel["locations"]]
        assert names == [written]

    async def test_a_tie_between_written_forms_goes_to_the_capitalised_one(
        self, db_pool, make_topic, make_source, make_geocoded
    ):
        from anveshak.api.db.provenance import get_topic_intelligence

        suffix = uuid.uuid4().hex[:8]
        key = f"khasab-{suffix}"
        await make_geocoded(key, "GPE", 26.18, 56.25)
        topic_id = await make_topic(name="Overview Locations Tie Casing Test")
        source_id = await make_source(name="Tie Casing Source")
        await _seed_item(db_pool, topic_id, source_id, [("GPE", key)])
        await _seed_item(db_pool, topic_id, source_id, [("GPE", f"Khasab-{suffix}")])

        intel = await get_topic_intelligence(db_pool, topic_id, boilerplate_min_items=10)

        assert [loc["location_name"] for loc in intel["locations"]] == [f"Khasab-{suffix}"]

    async def test_ties_are_ordered_by_name(self, db_pool, make_topic, make_source, make_geocoded):
        from anveshak.api.db.provenance import SQL_INTELLIGENCE_LOCATIONS

        suffix = uuid.uuid4().hex[:8]
        names = [f"{prefix}-{suffix}" for prefix in ("zeta", "alpha", "mu")]
        for name in names:
            await make_geocoded(name, "GPE", 10.0, 10.0)
        topic_id = await make_topic(name="Overview Locations Tie Test")
        source_id = await make_source(name="Tie Source")
        await _seed_item(db_pool, topic_id, source_id, [("GPE", n) for n in names])

        async with db_pool.acquire() as conn:
            rows = await conn.fetch(SQL_INTELLIGENCE_LOCATIONS, topic_id, 20)

        assert [r["location_name"] for r in rows] == sorted(names)


async def test_an_identifier_signal_is_measured_by_its_sources(db_pool, make_topic):
    """The topic's signal list ranked identifier signals LOW: no narrative cluster, no isc.

    Its card measures it by the sources carrying the identifier, so the list does too.
    """
    from anveshak.api.db.provenance import SQL_INTELLIGENCE_SIGNALS

    topic_id = await make_topic(name="Identifier measurement topic")
    async with db_pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO signals (id, topic_id, cluster_id, signal_type, description,
                                    evidence, status, created_at, updated_at, labels)
               VALUES ($1, $2, NULL, 'identifier_convergence', 'id', $3, 'new',
                       NOW(), NOW(), $4)""",
            str(uuid.uuid4()),
            topic_id,
            {"identifier_cluster_id": "ic-1", "source_count": 2},
            TEST_LABELS,
        )
        rows = await conn.fetch(SQL_INTELLIGENCE_SIGNALS, topic_id)

    assert [r["isc"] for r in rows] == [2]
