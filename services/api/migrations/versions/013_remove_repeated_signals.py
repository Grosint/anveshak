"""013_remove_repeated_signals

Each cluster detector deduplicated only within a 24 hour window, so once the
window passed it fired again on evidence it had already reported: once a day
live, and once per stage in a Replay (#73). The Situation timeline then showed
one confirmation as several, and an analyst reads each entry as a separate
finding.

The detectors now fire again only on new evidence. This removes the repeats
they wrote before, by the same rule each detector applies. A signal is a
repeat when an earlier signal of its type on its cluster already reported
what it reports:

  multi_source_convergence  an earlier one had as many independent sources
  mobilization_call         earlier calls already named every item it names
  manufactured_narrative    earlier ones had as many items and as many accounts
  cross_topic_convergence   an earlier one named the same other cluster

The earliest signal of each run is kept, so a signal stays dated by when its
evidence first appeared. A repeat linked to a case file would leave the case
file by cascade, so each case file holding a repeat is first linked to the
kept signals of the same type on the same cluster that came before it. Those
carry every piece of evidence the repeat did, so the case file loses none.
Each link added that way is written to the case file's audit log.

Nothing is lost. The removed signals and their case-file links are copied to
signals_repeated_013 and tracker_signals_repeated_013 first, with the status
an analyst gave them, and the downgrade puts them back. The added links stay
on downgrade, since the audit log records them and they link real evidence.

An index on (cluster_id, signal_type, created_at) serves both this migration
and the lookup every detector now makes before it fires.

Revision ID: 013
Revises: 012
Create Date: 2026-10-22 12:00:00.000000
"""

from alembic import op

revision = "013"
down_revision = "012"
branch_labels = None
depends_on = None

# The id of every signal that repeats evidence an earlier one reported.
_REPEATED_SIGNALS = """
    SELECT s.id FROM signals s
    WHERE s.cluster_id IS NOT NULL
      AND CASE s.signal_type
        WHEN 'multi_source_convergence' THEN
            jsonb_typeof(s.evidence->'independent_source_count') = 'number'
            AND EXISTS (
                SELECT 1 FROM signals e
                WHERE e.cluster_id = s.cluster_id
                  AND e.topic_id = s.topic_id
                  AND e.signal_type = s.signal_type
                  AND (e.created_at, e.id) < (s.created_at, s.id)
                  AND jsonb_typeof(e.evidence->'independent_source_count') = 'number'
                  AND (e.evidence->>'independent_source_count')::numeric
                      >= (s.evidence->>'independent_source_count')::numeric
            )
        WHEN 'mobilization_call' THEN
            jsonb_typeof(s.evidence->'content_item_ids') = 'array'
            AND EXISTS (
                SELECT 1 FROM signals e
                WHERE e.cluster_id = s.cluster_id
                  AND e.topic_id = s.topic_id
                  AND e.signal_type = s.signal_type
                  AND (e.created_at, e.id) < (s.created_at, s.id)
            )
            AND NOT EXISTS (
                SELECT 1
                FROM jsonb_array_elements_text(s.evidence->'content_item_ids') named(item_id)
                WHERE NOT EXISTS (
                    SELECT 1 FROM signals e
                    WHERE e.cluster_id = s.cluster_id
                      AND e.topic_id = s.topic_id
                  AND e.topic_id = s.topic_id
                      AND e.signal_type = s.signal_type
                      AND (e.created_at, e.id) < (s.created_at, s.id)
                      AND jsonb_typeof(e.evidence->'content_item_ids') = 'array'
                      AND e.evidence->'content_item_ids' ? named.item_id
                )
            )
        WHEN 'manufactured_narrative' THEN
            jsonb_typeof(s.evidence->'item_count') = 'number'
            AND jsonb_typeof(s.evidence->'account_count') = 'number'
            AND EXISTS (
                SELECT 1 FROM signals e
                WHERE e.cluster_id = s.cluster_id
                  AND e.topic_id = s.topic_id
                  AND e.signal_type = s.signal_type
                  AND (e.created_at, e.id) < (s.created_at, s.id)
                  AND jsonb_typeof(e.evidence->'item_count') = 'number'
                  AND (e.evidence->>'item_count')::numeric
                      >= (s.evidence->>'item_count')::numeric
            )
            AND EXISTS (
                SELECT 1 FROM signals e
                WHERE e.cluster_id = s.cluster_id
                  AND e.topic_id = s.topic_id
                  AND e.signal_type = s.signal_type
                  AND (e.created_at, e.id) < (s.created_at, s.id)
                  AND jsonb_typeof(e.evidence->'account_count') = 'number'
                  AND (e.evidence->>'account_count')::numeric
                      >= (s.evidence->>'account_count')::numeric
            )
        WHEN 'cross_topic_convergence' THEN
            s.evidence ? 'cluster_b_id'
            AND EXISTS (
                SELECT 1 FROM signals e
                WHERE e.cluster_id = s.cluster_id
                  AND e.topic_id = s.topic_id
                  AND e.signal_type = s.signal_type
                  AND (e.created_at, e.id) < (s.created_at, s.id)
                  AND e.evidence->>'cluster_b_id' = s.evidence->>'cluster_b_id'
            )
        ELSE false
      END
"""

INDEX_CLUSTER_SIGNALS = """
    CREATE INDEX IF NOT EXISTS idx_signals_cluster_type
    ON signals (cluster_id, signal_type, created_at)
"""

ARCHIVE_SIGNALS_TABLE = """
    CREATE TABLE IF NOT EXISTS signals_repeated_013 (LIKE signals INCLUDING DEFAULTS)
"""

ARCHIVE_LINKS_TABLE = """
    CREATE TABLE IF NOT EXISTS tracker_signals_repeated_013
    (LIKE tracker_signals INCLUDING DEFAULTS)
"""

ARCHIVE_REPEATED_SIGNALS = f"""
    WITH repeats AS ({_REPEATED_SIGNALS})
    INSERT INTO signals_repeated_013
    SELECT * FROM signals WHERE id IN (SELECT id FROM repeats)
"""

ARCHIVE_CASE_FILE_LINKS = f"""
    WITH repeats AS ({_REPEATED_SIGNALS})
    INSERT INTO tracker_signals_repeated_013
    SELECT * FROM tracker_signals WHERE signal_id IN (SELECT id FROM repeats)
"""

# Linking adds no signal, so every statement here sees the same repeats.
RELINK_CASE_FILES = f"""
    WITH repeats AS ({_REPEATED_SIGNALS}),
    linked AS (
        INSERT INTO tracker_signals (tracker_id, signal_id, linked_at, linked_by)
        SELECT ts.tracker_id, e.id, MIN(ts.linked_at), MIN(ts.linked_by)
        FROM tracker_signals ts
        JOIN signals s ON s.id = ts.signal_id
        JOIN signals e
          ON e.cluster_id = s.cluster_id
         AND e.topic_id = s.topic_id
         AND e.signal_type = s.signal_type
         AND (e.created_at, e.id) < (s.created_at, s.id)
        WHERE ts.signal_id IN (SELECT id FROM repeats)
          AND e.id NOT IN (SELECT id FROM repeats)
        GROUP BY ts.tracker_id, e.id
        ON CONFLICT (tracker_id, signal_id) DO NOTHING
        RETURNING tracker_id, signal_id
    )
    INSERT INTO tracker_audit_log (id, tracker_id, action, actor_id, detail)
    SELECT gen_random_uuid()::text, tracker_id, 'signal_linked', 'migration:013',
           jsonb_build_object(
               'signal_id', signal_id,
               'reason', 'carries the evidence of a repeated signal removed by #73'
           )
    FROM linked
"""

DELETE_REPEATED_SIGNALS = f"""
    WITH repeats AS ({_REPEATED_SIGNALS})
    DELETE FROM signals WHERE id IN (SELECT id FROM repeats)
"""

# In order. Exposed so a test can run them inside a transaction it rolls back.
UPGRADE_STATEMENTS = (
    INDEX_CLUSTER_SIGNALS,
    ARCHIVE_SIGNALS_TABLE,
    ARCHIVE_LINKS_TABLE,
    ARCHIVE_REPEATED_SIGNALS,
    ARCHIVE_CASE_FILE_LINKS,
    RELINK_CASE_FILES,
    DELETE_REPEATED_SIGNALS,
)

# A cluster or topic deleted since is not restored. The signal comes back
# without its cluster, as ON DELETE SET NULL would have left it, and a signal
# whose topic is gone stays archived.
RESTORE_STATEMENTS = (
    """
    INSERT INTO signals (
        id, topic_id, cluster_id, signal_type, description, evidence, status,
        delivered_at, created_at, updated_at, labels
    )
    SELECT r.id, r.topic_id, nc.id, r.signal_type, r.description, r.evidence, r.status,
           r.delivered_at, r.created_at, r.updated_at, r.labels
    FROM signals_repeated_013 r
    JOIN topics t ON t.id = r.topic_id
    LEFT JOIN narrative_clusters nc ON nc.id = r.cluster_id
    ON CONFLICT (id) DO NOTHING
    """,
    """
    INSERT INTO tracker_signals (tracker_id, signal_id, linked_at, linked_by)
    SELECT r.tracker_id, r.signal_id, r.linked_at, r.linked_by
    FROM tracker_signals_repeated_013 r
    JOIN trackers t ON t.id = r.tracker_id
    JOIN signals s ON s.id = r.signal_id
    ON CONFLICT (tracker_id, signal_id) DO NOTHING
    """,
    "DROP TABLE IF EXISTS tracker_signals_repeated_013",
    "DROP TABLE IF EXISTS signals_repeated_013",
    "DROP INDEX IF EXISTS idx_signals_cluster_type",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for statement in RESTORE_STATEMENTS:
        op.execute(statement)
