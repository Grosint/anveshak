"""012_unwrap_double_encoded_jsonb

The API's pool registers a jsonb codec, so JSON text bound straight to a
jsonb parameter was encoded a second time and stored as a JSON string rather
than an object. The audit trail and the Case tables were written that way.
Their inserts now cast with ::text::jsonb (#65); this unwraps the rows
written before, so every row of a column has one shape.

Only a string whose content is itself a JSON object or array is unwrapped.
Anything else is left as it is.

Revision ID: 012
Revises: 011
Create Date: 2026-10-19 12:00:00.000000
"""

from alembic import op

revision = "012"
down_revision = "011"
branch_labels = None
depends_on = None

# (table, column) pairs whose inserts bound JSON text to a jsonb parameter.
COLUMNS = (
    ("audit_trail", "details"),
    ("audit_trail", "labels"),
    ("trackers", "labels"),
    ("tracker_notes", "labels"),
    ("tracker_audit_log", "detail"),
)


def unwrap_sql(table: str, column: str) -> str:
    """The UPDATE that unwraps one column. Exposed so a test can run it."""
    return f"""
        UPDATE {table}
        SET {column} = ({column} #>> '{{}}')::jsonb
        WHERE jsonb_typeof({column}) = 'string'
          AND {column} #>> '{{}}' ~ '^\\s*[\\[{{]'
    """


def upgrade() -> None:
    for table, column in COLUMNS:
        op.execute(unwrap_sql(table, column))


def downgrade() -> None:
    """Nothing to undo.

    Which rows were double encoded is not recorded, and re-encoding them
    would only restore the defect.
    """
