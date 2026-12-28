"""005_translation_progress

Record how far an item's translation has got, so a long item is translated a
chunk per job instead of being cut at the first chunk.

translation_pending_from is the offset in clean_text, in characters, where
the next chunk starts. NULL means nothing is left to translate, which is every
existing row and every item that needed no more than one chunk. An item with
a pending offset is held out of clustering, signals and RAG until it clears,
so it is clustered once, on the entities of its whole text.

translation_pending_since is when the item entered the pending state or last
advanced in it. The analyst scheduler's sweep reads it to re-enqueue a chunk
that was lost, and to give up on one that never finishes.

Revision ID: 005
Revises: 004
Create Date: 2026-11-17 00:00:00.000000
"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "005"
down_revision = "004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE content_items ADD COLUMN translation_pending_from INTEGER")
    op.execute("ALTER TABLE content_items ADD COLUMN translation_pending_since TIMESTAMPTZ")
    op.execute(
        "ALTER TABLE content_items ADD CONSTRAINT content_items_translation_pending_from_check "
        "CHECK (translation_pending_from >= 0)"
    )
    # Pending items are few and the sweep reads only them.
    op.execute(
        "CREATE INDEX idx_content_items_translation_pending "
        "ON content_items(translation_pending_since) "
        "WHERE translation_pending_from IS NOT NULL"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_content_items_translation_pending")
    op.execute(
        "ALTER TABLE content_items "
        "DROP CONSTRAINT IF EXISTS content_items_translation_pending_from_check"
    )
    op.execute("ALTER TABLE content_items DROP COLUMN IF EXISTS translation_pending_since")
    op.execute("ALTER TABLE content_items DROP COLUMN IF EXISTS translation_pending_from")
