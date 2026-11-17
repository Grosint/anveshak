"""Completing an item's translation a chunk at a time.

analyse_content translates the first translation_max_chars of an item. When
text is left, it records the offset the next chunk starts at in
content_items.translation_pending_from and enqueues translate_chunk, which
translates the next chunk, appends it, and either records the next offset or
clears it. NULL means complete, and only a complete item is read by
clustering, signals and RAG (anveshak.quality_db.SQL_TRANSLATION_COMPLETE).

Completion is the one moment the entity MinHash covers the whole item, so it
is recomputed then, from every NER entity stored for the item. Every path to
completion goes through finish_translation: the last chunk, an abandoned
chunk, and the scheduler giving up on a chunk that never finished.
"""

from __future__ import annotations

from datetime import datetime

import structlog
from anveshak.db import DBConnection

from .entity_minhash import compute_entity_minhash
from .identifiers import IDENTIFIER_TYPES
from .settings import settings
from .translation import has_words

log = structlog.get_logger(__name__)

# The MinHash is a fingerprint of the named entities. Identifiers are stored
# in the same table and are left out, as analyse_content leaves them out.
SQL_NER_ENTITY_TEXTS = """
    SELECT entity_text FROM extracted_entities
    WHERE content_item_id = $1 AND entity_type <> ALL($2::text[])
"""

# Guarded on the offset the caller saw, so two paths completing one item, such
# as a chunk and the scheduler's give-up, write once.
SQL_FINISH_TRANSLATION = """
    UPDATE content_items
    SET translation_pending_from = NULL,
        translation_pending_since = NULL,
        entity_minhash = $2::bigint[],
        updated_at = $4::timestamptz
    WHERE id = $1 AND translation_pending_from = $3
"""


def next_offset(text: str, consumed: int, *, content_item_id: str) -> int | None:
    """The offset the next chunk starts at, or None when nothing is left.

    Nothing is left when the text is consumed, when what remains has no
    letter or digit, or when translation_max_total_chars is reached.
    """
    if consumed >= len(text) or not has_words(text[consumed:]):
        return None
    if consumed >= settings.translation_max_total_chars:
        log.info(
            "translation.total_cap_reached",
            content_item_id=content_item_id,
            translated_chars=consumed,
            untranslated_chars=len(text) - consumed,
            max_total_chars=settings.translation_max_total_chars,
        )
        return None
    return consumed


def chunk_budget(offset: int) -> int:
    """Source chars the chunk starting at offset may translate."""
    return min(settings.translation_max_chars, settings.translation_max_total_chars - offset)


async def item_minhash(
    conn: DBConnection, content_item_id: str, also: list[str] | None = None
) -> list[int] | None:
    """The entity MinHash over every NER entity stored for the item.

    also adds entity texts not stored yet, such as those of the chunk whose
    UPDATE completes the item in the same statement.
    """
    rows = await conn.fetch(SQL_NER_ENTITY_TEXTS, content_item_id, sorted(IDENTIFIER_TYPES))
    texts = [r["entity_text"] for r in rows] + list(also or [])
    return compute_entity_minhash(texts, settings.minhash_num_perm)


async def finish_translation(
    conn: DBConnection, content_item_id: str, offset: int, now: datetime
) -> bool:
    """Mark the item complete and fingerprint all its entities.

    offset is the pending offset the caller saw. Returns False when the item
    has moved on meanwhile, and then writes nothing.
    """
    minhash = await item_minhash(conn, content_item_id)
    status = await conn.execute(SQL_FINISH_TRANSLATION, content_item_id, minhash, offset, now)
    return status == "UPDATE 1"
