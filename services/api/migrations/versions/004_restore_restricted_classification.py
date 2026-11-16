"""004_restore_restricted_classification

Restore the classification that the analyst's NLP update overwrote.

Until the analyst merged its labels into the stored ones, SQL_UPDATE_CONTENT_NLP
replaced content_items.labels with a fresh value carrying classification OPEN
and domain osint. Every analysed dark-web item lost its RESTRICTED
classification that way. Entities extracted from an item were always written
OPEN, whatever the item's classification.

Upgrade, in order:

1. A content item from a source on platform 'darkweb' is set back to
   classification RESTRICTED and domain darkweb, the labels the dark-web
   scraper writes. Its other keys are kept.
2. An extracted entity takes the classification, domain and owner_org of the
   item it came from, which is what the analyst now writes.

Downgrade does nothing: restoring a classification that should never have been
lowered is not something to undo.

Revision ID: 004
Revises: 003
Create Date: 2026-11-16 00:00:00.000000
"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "004"
down_revision = "003"
branch_labels = None
depends_on = None

SQL_RESTORE_DARKWEB_ITEMS = """
UPDATE content_items ci
SET labels = ci.labels || '{"classification": "RESTRICTED", "domain": "darkweb"}'::jsonb
FROM sources s
WHERE s.id = ci.source_id
  AND s.platform = 'darkweb'
  AND (ci.labels->>'classification' IS DISTINCT FROM 'RESTRICTED'
       OR ci.labels->>'domain' IS DISTINCT FROM 'darkweb')
"""

SQL_ENTITIES_INHERIT_ITEM_CLASSIFICATION = """
UPDATE extracted_entities ee
SET labels = ee.labels || jsonb_strip_nulls(jsonb_build_object(
        'classification', ci.labels->>'classification',
        'domain', ci.labels->>'domain',
        'owner_org', ci.labels->>'owner_org'
    ))
FROM content_items ci
WHERE ci.id = ee.content_item_id
  AND (ee.labels->>'classification' IS DISTINCT FROM ci.labels->>'classification'
       OR ee.labels->>'domain' IS DISTINCT FROM ci.labels->>'domain')
"""


def upgrade() -> None:
    op.execute(SQL_RESTORE_DARKWEB_ITEMS)
    op.execute(SQL_ENTITIES_INHERIT_ITEM_CLASSIFICATION)


def downgrade() -> None:
    pass
