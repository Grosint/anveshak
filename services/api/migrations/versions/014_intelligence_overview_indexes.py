"""014_intelligence_overview_indexes

Index the two queries that made the topic Intelligence tab take about 15s
to load (#83).

Key Identifiers. The query filters on IDENTIFIER_TYPES, and that tuple
gained AIRCRAFT_ID after migration 003 last rebuilt the partial index. The
planner can only use a partial index when the query's type list falls
inside the index predicate, so it stopped using this one and read the
whole (entity_type, entity_text) index instead. Neither index carried
content_item_id, so every match also cost a heap fetch. The index is
rebuilt here over the full type list, with content_item_id as an INCLUDE
column, so the query is answered by an index-only scan.

Key Locations. The query joins on LOWER(entity_text) for GPE, LOC and FAC
entities, and no index covered that expression, so it scanned the whole
table and sorted every location mention. The partial expression index lets
the planner start from the geocoded names and read only their mentions.
PostgreSQL only plans an index-only scan when the plain column is in the
index too, even when the query reads just the expression, so entity_text
is an INCLUDE column.

IDENTIFIER_INDEX_TYPES and LOCATION_INDEX_TYPES are frozen here, as a
migration must be. tests/unit/test_intelligence_overview_indexes.py fails
when they no longer match the types the API queries, which is the signal
that a new migration has to rebuild the index.

Both indexes are built CONCURRENTLY, so analysis workers can keep writing
entities during the build. The identifier index is built under a temporary
name and swapped in, so the table is never without it. A failed concurrent
build leaves an invalid index behind, and each build drops it first, so a
rerun after a failure succeeds.

Revision ID: 014
Revises: 013
Create Date: 2026-10-25 12:00:00.000000
"""

from alembic import op

revision = "014"
down_revision = "013"
branch_labels = None
depends_on = None

IDENTIFIER_INDEX_TYPES = (
    "PHONE_IN",
    "PHONE_INTL",
    "UPI",
    "EMAIL",
    "CRYPTO_BTC",
    "CRYPTO_ETH",
    "CRYPTO_TRC20",
    "TELEGRAM_HANDLE",
    "INSTAGRAM_HANDLE",
    "FACEBOOK_HANDLE",
    "X_HANDLE",
    "URL_DOMAIN",
    "GSTIN",
    "UDYAM",
    "PAN",
    "IFSC",
    "BANK_ACCOUNT",
    "SEBI_REG",
    "AIRCRAFT_ID",
)

LOCATION_INDEX_TYPES = ("GPE", "LOC", "FAC")

# The predicate migration 003 built, restored by the downgrade.
_IDENTIFIER_TYPES_003 = (
    "PHONE_IN",
    "PHONE_INTL",
    "UPI",
    "EMAIL",
    "CRYPTO_BTC",
    "CRYPTO_ETH",
    "CRYPTO_TRC20",
    "TELEGRAM_HANDLE",
    "INSTAGRAM_HANDLE",
    "FACEBOOK_HANDLE",
    "X_HANDLE",
    "URL_DOMAIN",
    "GSTIN",
    "UDYAM",
    "PAN",
    "IFSC",
    "BANK_ACCOUNT",
    "SEBI_REG",
)


def _in_list(types: tuple[str, ...]) -> str:
    return ", ".join(f"'{t}'" for t in types)


def _swap_identifier_index(definition: str) -> None:
    op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_entities_identifier_types_new")
    op.execute(f"CREATE INDEX CONCURRENTLY idx_entities_identifier_types_new {definition}")
    op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_entities_identifier_types")
    op.execute(
        "ALTER INDEX idx_entities_identifier_types_new RENAME TO idx_entities_identifier_types"
    )


def upgrade() -> None:
    with op.get_context().autocommit_block():
        _swap_identifier_index(f"""
            ON extracted_entities(entity_type, entity_text)
            INCLUDE (content_item_id)
            WHERE entity_type IN ({_in_list(IDENTIFIER_INDEX_TYPES)})
        """)
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_entities_location_text")
        op.execute(f"""
            CREATE INDEX CONCURRENTLY idx_entities_location_text
            ON extracted_entities((LOWER(entity_text)), content_item_id)
            INCLUDE (entity_text)
            WHERE entity_type IN ({_in_list(LOCATION_INDEX_TYPES)})
        """)


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_entities_location_text")
        _swap_identifier_index(f"""
            ON extracted_entities(entity_type, entity_text)
            WHERE entity_type IN ({_in_list(_IDENTIFIER_TYPES_003)})
        """)
