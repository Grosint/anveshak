"""010_situations

A Situation is one developing story inside a Topic, assembled from the
Narrative Clusters bound to it (#58, #60). See ADR 0008.

Identity is stored and content is not. These two tables hold the id, the
name, when it was named, and membership. The timeline, the phase and the
pooled independent source count are computed from signals and content_items
on every read, so a stored arc can never disagree with its own evidence.

org_id sits on situations because it is a root entity reachable by its own
UUID. situation_clusters inherits through the FK and carries none, per the
root-tables-only rule.

A cluster belongs to at most one Situation, which the unique index on
situation_clusters.cluster_id enforces. Without it two binding passes racing
on one Topic could file the same cluster under two stories.

Revision ID: 010
Revises: 009
Create Date: 2026-10-14 10:00:00.000000
"""

from alembic import op

revision = "010"
down_revision = "009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS situations (
            id           TEXT        NOT NULL PRIMARY KEY,
            org_id       TEXT        NOT NULL REFERENCES organizations(id),
            topic_id     TEXT        NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
            name         TEXT,
            named_at     TIMESTAMPTZ,
            name_history JSONB       NOT NULL DEFAULT '[]'::jsonb,
            archived_at  TIMESTAMPTZ,
            created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            labels       JSONB       NOT NULL
        )
    """)
    # The list route reads a Topic's live Situations, so the partial index
    # matches the query exactly.
    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_situations_topic_active
        ON situations(topic_id) WHERE archived_at IS NULL
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_situations_org
        ON situations(org_id)
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS situation_clusters (
            situation_id  TEXT        NOT NULL
                REFERENCES situations(id) ON DELETE CASCADE,
            cluster_id    TEXT        NOT NULL
                REFERENCES narrative_clusters(id) ON DELETE CASCADE,
            binding_score REAL,
            bound_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (situation_id, cluster_id)
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_situation_clusters_cluster
        ON situation_clusters(cluster_id)
    """)

    # Row-level security, matching candidate_topics in 006. The policy is a
    # safety net that is not yet armed, because nothing executes SET LOCAL
    # app.current_org. Isolation rests on verify_topic_access() plus the
    # explicit org_id in every query until it is.
    op.execute("ALTER TABLE situations ENABLE ROW LEVEL SECURITY")
    op.execute("DROP POLICY IF EXISTS org_isolation_situations ON situations")
    op.execute("""
        CREATE POLICY org_isolation_situations ON situations
        USING (
            current_setting('app.current_org', true) = ''
            OR org_id = current_setting('app.current_org', true)
        )
    """)

    # 001 granted on ALL TABLES once, so a table created later is not
    # covered. The binding job connects as anveshak_worker.
    op.execute("GRANT ALL ON situations TO anveshak_worker")
    op.execute("GRANT ALL ON situation_clusters TO anveshak_worker")


def downgrade() -> None:
    """Drops both tables, and every Situation identity with them.

    Membership is recomputed by the next binding pass, but the ids are not
    recoverable: anything that referenced a Situation by id loses it.
    """
    op.execute("DROP TABLE IF EXISTS situation_clusters")
    op.execute("DROP TABLE IF EXISTS situations")
