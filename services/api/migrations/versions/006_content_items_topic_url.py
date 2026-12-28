"""006_content_items_topic_url

Index content_items by topic and a hash of the URL.

Every RSS poll looks a feed's entry URLs up within its topic, once per feed, to
skip the page fetch for an entry already stored and unchanged
(SQL_STORED_RSS_ENTRIES). SQL_URL_ALREADY_STORED reads the same pair for every
summary fallback. Without the index each lookup walks the topic's rows.

md5(url) rather than url: a btree entry holds about 2.7 kB, and a URL is
scraped input with no length cap. Indexing the column itself would make an
insert with a longer URL fail, on every writer of content_items. The queries
match md5(url) and then compare the URL in full.

Revision ID: 006
Revises: 005
Create Date: 2026-11-17 00:00:00.000000
"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "006"
down_revision = "005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE INDEX idx_content_items_topic_url ON content_items(topic_id, md5(url))")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_content_items_topic_url")
