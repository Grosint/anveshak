"""007_regeocode_countries

Clear the geocodes the old resolution rules produced, so they are made again.

geocoding.py looked a name up as a city before a country, and found a
country's capital by name across the world. Panama was placed in Florida,
Liberia in Costa Rica, Jordan in Hong Kong. The rules now place a country at
its own capital. geocoded_locations is a cache of those rules' answers, and
nothing re-resolves a name it already holds, so the rows the rules made are
deleted here. The hourly backfill_geocoding job geocodes them again.

Only rows from the rules themselves go: geonamescache answers, and names the
rules could not resolve, which the capital fallback may now resolve. The
custom overlay is curated coordinates and is kept.

Revision ID: 007
Revises: 006
Create Date: 2026-11-18 00:00:00.000000
"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "007"
down_revision = "006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "DELETE FROM geocoded_locations WHERE geocode_source IN ('geonamescache', 'unresolved')"
    )


def downgrade() -> None:
    # A cache: the deleted rows are made again by backfill_geocoding, under
    # whichever rules the analyst runs. There is nothing to restore.
    pass
