"""003_jsonb_objects

Repair JSONB values that were stored as JSON string scalars, make the database
refuse a string where an object belongs, and dismiss the duplicate identifier
signals the bug produced (ADR 0012).

Every service pool registered a codec that serialises a jsonb parameter, and
most writers serialised it first with json.dumps. Postgres stored the result as
a JSON string scalar, '"{...}"', so `labels->>'key'` and `evidence->>'key'`
returned NULL for every such row. Where a writer merged into one of those
values with `||`, Postgres built an array of the string and the new object.

Upgrade, in order:

1. Every jsonb column of every base table, read from information_schema rather
   than a hand list, has its string scalars unwrapped until the value is no
   longer a string.
2. Every `labels` and `evidence` column also has its merge arrays collapsed
   into one object, later elements winning. Real array columns
   (situations.name_history, geocoded_locations.alternatives_json, ...) are
   only unwrapped, never collapsed.
3. Every `labels` and `evidence` column gets
   CHECK (jsonb_typeof(col) = 'object'), so a writer that reintroduces the bug
   fails at insert. This backs architectural rule 2 at the database level.
4. Duplicate identifier_convergence signals are dismissed. Per
   evidence->>'identifier_cluster_id', the first signal is kept, and so is each
   later one that falls 24h or more after the last kept signal, which is what
   the dedup would have produced had it worked. Only status 'new' rows are
   touched, so an analyst's acknowledgement is never overridden. Rows are kept,
   and each dismissal writes an audit_trail row like the dismiss route does.

Downgrade drops the constraints only. The data repair and the dismissals are
one-way: the double-encoded form carried no information the repaired form
lacks, so there is nothing to restore.

Revision ID: 003
Revises: 002
Create Date: 2026-11-16 00:00:00.000000
"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "003"
down_revision = "002"
branch_labels = None
depends_on = None

# Session-scoped helpers: pg_temp functions vanish with the migration's
# connection, so nothing is left behind in the schema.
UNWRAP_FN = "pg_temp.anveshak_jsonb_unwrap"
COLLAPSE_FN = "pg_temp.anveshak_jsonb_collapse"

# Peel string layers off until the value is not a string. A string that does
# not parse as JSON is returned as it is: for a labels or evidence column the
# CHECK added afterwards then fails the migration loudly, which is the right
# outcome for a value nobody can interpret.
#
# Only text that a serialiser produced is unwrapped: an object, an array or a
# further string layer. A genuine text value that happens to parse as a
# number, boolean or null ("5", "true") is left as the string it was stored as.
SQL_CREATE_UNWRAP = f"""
CREATE OR REPLACE FUNCTION {UNWRAP_FN}(value jsonb) RETURNS jsonb
LANGUAGE plpgsql IMMUTABLE AS $$
BEGIN
    WHILE jsonb_typeof(value) = 'string'
          AND left(ltrim(value #>> '{{}}'), 1) IN ('{{', '[', '"') LOOP
        BEGIN
            value := (value #>> '{{}}')::jsonb;
        EXCEPTION WHEN invalid_text_representation THEN
            RETURN value;
        END;
    END LOOP;
    RETURN value;
END
$$
"""

# Unwrap, then fold a merge array into one object. Any element that is not an
# object after unwrapping means the array was not built by a `||` merge, so the
# function refuses it rather than guessing.
SQL_CREATE_COLLAPSE = f"""
CREATE OR REPLACE FUNCTION {COLLAPSE_FN}(value jsonb) RETURNS jsonb
LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
    element jsonb;
    merged jsonb := '{{}}'::jsonb;
BEGIN
    value := {UNWRAP_FN}(value);
    IF jsonb_typeof(value) IS DISTINCT FROM 'array' THEN
        RETURN value;
    END IF;
    FOR element IN SELECT e FROM jsonb_array_elements(value) AS e LOOP
        element := {COLLAPSE_FN}(element);
        IF jsonb_typeof(element) IS DISTINCT FROM 'object' THEN
            RAISE EXCEPTION 'cannot collapse jsonb array holding a %: %',
                jsonb_typeof(element), left(value::text, 200);
        END IF;
        merged := merged || element;
    END LOOP;
    RETURN merged;
END
$$
"""  # nosec B608 - interpolates module constants only, never input

SQL_REPAIR_ALL_COLUMNS = f"""
DO $$
DECLARE
    col record;
    object_column boolean;
BEGIN
    FOR col IN
        SELECT c.table_name, c.column_name
        FROM information_schema.columns c
        JOIN information_schema.tables t
          ON t.table_schema = c.table_schema AND t.table_name = c.table_name
        WHERE c.table_schema = 'public'
          AND t.table_type = 'BASE TABLE'
          AND c.data_type = 'jsonb'
        ORDER BY c.table_name, c.column_name
    LOOP
        object_column := col.column_name IN ('labels', 'evidence');
        IF object_column THEN
            EXECUTE format(
                'UPDATE %I SET %I = {COLLAPSE_FN}(%I) '
                'WHERE jsonb_typeof(%I) IN (''string'', ''array'')',
                col.table_name, col.column_name, col.column_name, col.column_name
            );
        ELSE
            EXECUTE format(
                'UPDATE %I SET %I = {UNWRAP_FN}(%I) WHERE jsonb_typeof(%I) = ''string''',
                col.table_name, col.column_name, col.column_name, col.column_name
            );
        END IF;
    END LOOP;
END
$$
"""  # nosec B608 - interpolates module constants only, never input

# Constraint names follow <table>_<column>_is_object. A table added later
# carries its own CHECK in its migration; test_jsonb_objects_migration.py
# fails on a labels or evidence column without one.
SQL_ADD_OBJECT_CHECKS = """
DO $$
DECLARE
    col record;
BEGIN
    FOR col IN
        SELECT c.table_name, c.column_name
        FROM information_schema.columns c
        JOIN information_schema.tables t
          ON t.table_schema = c.table_schema AND t.table_name = c.table_name
        WHERE c.table_schema = 'public'
          AND t.table_type = 'BASE TABLE'
          AND c.data_type = 'jsonb'
          AND c.column_name IN ('labels', 'evidence')
        ORDER BY c.table_name, c.column_name
    LOOP
        EXECUTE format(
            'ALTER TABLE %I DROP CONSTRAINT IF EXISTS %I',
            col.table_name,
            col.table_name || '_' || col.column_name || '_is_object'
        );
        EXECUTE format(
            'ALTER TABLE %I ADD CONSTRAINT %I CHECK (jsonb_typeof(%I) = ''object'')',
            col.table_name,
            col.table_name || '_' || col.column_name || '_is_object',
            col.column_name
        );
    END LOOP;
END
$$
"""

# Drops exactly the constraints the upgrade added, named from the same column
# list, so a later migration's own *_is_object constraint is left alone.
SQL_DROP_OBJECT_CHECKS = """
DO $$
DECLARE
    col record;
BEGIN
    FOR col IN
        SELECT c.table_name, c.column_name
        FROM information_schema.columns c
        JOIN information_schema.tables t
          ON t.table_schema = c.table_schema AND t.table_name = c.table_name
        WHERE c.table_schema = 'public'
          AND t.table_type = 'BASE TABLE'
          AND c.data_type = 'jsonb'
          AND c.column_name IN ('labels', 'evidence')
    LOOP
        EXECUTE format(
            'ALTER TABLE %I DROP CONSTRAINT IF EXISTS %I',
            col.table_name,
            col.table_name || '_' || col.column_name || '_is_object'
        );
    END LOOP;
END
$$
"""

# Walk each identifier cluster's open signals oldest first. A signal is kept
# when it is the first, or 24h or more after the last kept one; the rest are
# the duplicates the broken dedup let through.
SQL_DISMISS_DUPLICATE_IDENTIFIER_SIGNALS = """
DO $$
DECLARE
    sig record;
    current_cluster text := NULL;
    kept_at timestamptz;
    kept_id text;
BEGIN
    FOR sig IN
        SELECT id, evidence->>'identifier_cluster_id' AS identifier_cluster_id, created_at
        FROM signals
        WHERE signal_type = 'identifier_convergence'
          AND evidence ? 'identifier_cluster_id'
        ORDER BY evidence->>'identifier_cluster_id', created_at, id
    LOOP
        IF current_cluster IS DISTINCT FROM sig.identifier_cluster_id
           OR sig.created_at >= kept_at + INTERVAL '24 hours' THEN
            current_cluster := sig.identifier_cluster_id;
            kept_at := sig.created_at;
            kept_id := sig.id;
            CONTINUE;
        END IF;

        -- delivered_at is set so the WebSocket loop never pushes a dismissed
        -- duplicate that had not gone out yet.
        UPDATE signals
        SET status = 'dismissed', updated_at = NOW(),
            delivered_at = COALESCE(delivered_at, NOW())
        WHERE id = sig.id AND status = 'new';
        IF FOUND THEN
            INSERT INTO audit_trail
                (id, user_id, action, resource_type, resource_id, details,
                 ip_address, created_at, labels)
            VALUES (
                gen_random_uuid()::text, 'system:migration-003', 'signal.dismiss',
                'signal', sig.id,
                jsonb_build_object(
                    'reason', 'duplicate identifier_convergence signal (ADR 0012)',
                    'kept_signal_id', kept_id,
                    'identifier_cluster_id', sig.identifier_cluster_id
                ),
                '', NOW(),
                '{"classification": "OPEN", "domain": "audit", "owner_org": "anveshak"}'::jsonb
            );
        END IF;
    END LOOP;
END
$$
"""


def upgrade() -> None:
    op.execute(SQL_CREATE_UNWRAP)
    op.execute(SQL_CREATE_COLLAPSE)
    op.execute(SQL_REPAIR_ALL_COLUMNS)
    op.execute(SQL_ADD_OBJECT_CHECKS)
    op.execute(SQL_DISMISS_DUPLICATE_IDENTIFIER_SIGNALS)


def downgrade() -> None:
    op.execute(SQL_DROP_OBJECT_CHECKS)
