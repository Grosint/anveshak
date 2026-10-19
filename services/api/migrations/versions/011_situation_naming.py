"""011_situation_naming

A Situation is named once, over its full membership, and the name is frozen
with named_at (#62). See ADR 0008.

Re-naming happens when membership has turned over past a configured
fraction, and turnover is measured against the clusters the current name was
chosen from. That set has to be recorded at naming time, because membership
moves on every binding pass and the clusters a name was chosen from cannot be
recovered afterwards. named_cluster_ids holds it.

name_history already exists from 010; this migration only adds the set.

Revision ID: 011
Revises: 010
Create Date: 2026-10-19 10:00:00.000000
"""

from alembic import op

revision = "011"
down_revision = "010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE situations
        ADD COLUMN IF NOT EXISTS named_cluster_ids TEXT[] NOT NULL DEFAULT '{}'
    """)


def downgrade() -> None:
    """Drops the record of what each name was chosen from.

    The names stay. Upgraded again, the column comes back empty, which the
    binding pass reads as complete turnover, so every named Situation is
    named again once.
    """
    op.execute("ALTER TABLE situations DROP COLUMN IF EXISTS named_cluster_ids")
