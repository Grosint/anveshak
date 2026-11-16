"""002_quality_verdict

Record the gate and the ruleset of every content quality verdict, and make
the database refuse a row without one (ADR 0011).

content_quality loses its DEFAULT 'good'. A writer that forgets to classify
now fails at insert instead of defaulting to usable, which is how social,
tipline and vision items were all stored as good without ever being judged.

Existing rows are backfilled as gate 'legacy' under ruleset '0:legacy'. That
ruleset is deliberately older than any real one, so
scripts/reclassify_quality.py reclassifies every row decided before this.

Revision ID: 002
Revises: 001
Create Date: 2026-11-16 00:00:00.000000
"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "002"
down_revision = "001"
branch_labels = None
depends_on = None

LEGACY_GATE = "legacy"
LEGACY_RULESET = "0:legacy"


def upgrade() -> None:
    op.execute("ALTER TABLE content_items ADD COLUMN quality_gate TEXT")
    op.execute("ALTER TABLE content_items ADD COLUMN quality_ruleset TEXT")
    op.execute(
        f"UPDATE content_items SET quality_gate = '{LEGACY_GATE}', "
        f"quality_ruleset = '{LEGACY_RULESET}'"
    )
    op.execute("ALTER TABLE content_items ALTER COLUMN quality_gate SET NOT NULL")
    op.execute("ALTER TABLE content_items ALTER COLUMN quality_ruleset SET NOT NULL")
    op.execute("ALTER TABLE content_items ALTER COLUMN content_quality DROP DEFAULT")
    op.execute(
        "ALTER TABLE content_items ADD CONSTRAINT content_items_quality_check "
        "CHECK (content_quality IN ('good', 'low_quality'))"
    )
    # The reclassify script selects rows decided under any ruleset but the
    # current one; that is every row once, and a handful after a tuning change.
    op.execute(
        "CREATE INDEX idx_content_items_quality_ruleset ON content_items(quality_ruleset)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_content_items_quality_ruleset")
    op.execute("ALTER TABLE content_items DROP CONSTRAINT IF EXISTS content_items_quality_check")
    op.execute("ALTER TABLE content_items ALTER COLUMN content_quality SET DEFAULT 'good'")
    op.execute("ALTER TABLE content_items DROP COLUMN IF EXISTS quality_ruleset")
    op.execute("ALTER TABLE content_items DROP COLUMN IF EXISTS quality_gate")
