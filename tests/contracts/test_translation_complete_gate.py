"""Every reader of clustering, signal and RAG input skips a half-translated item.

An item longer than one translation chunk is translated a chunk per job, and
its entities and its translation grow with each chunk. Until the last chunk
lands, clustering it would fingerprint it on part of its entities, a signal
would count it on that cluster, and RAG would quote half a translation. So
each reader below applies anveshak.quality_db.SQL_TRANSLATION_COMPLETE. The
readers spell the predicate out, so the SQL stays a plain literal, and this
test is what keeps them to the one spelling.

Near-duplicate detection reads the clustering queries, and every reader that
reaches items through cluster membership inherits the gate from them.

SQL_UNCLUSTERED_IDENTIFIERS is deliberately absent: identifiers are read from
the whole source text in analyse_content, so they are complete before the
first chunk is.

pytest.mark.unit: imports SQL constants only.
"""

from __future__ import annotations

import pytest
from anveshak.quality_db import SQL_TRANSLATION_COMPLETE

pytestmark = pytest.mark.unit


def _gated() -> dict[str, str]:
    from anveshak.analyst import clustering, scheduler
    from anveshak.reporter import db as reporter_db

    return {
        "clustering.SQL_TOPIC_EMBEDDINGS": clustering.SQL_TOPIC_EMBEDDINGS,
        "clustering.SQL_TOPIC_EMBEDDINGS_WINDOWED": clustering.SQL_TOPIC_EMBEDDINGS_WINDOWED,
        "clustering.SQL_UNCLUSTERED_EMBEDDINGS_WINDOWED": (
            clustering.SQL_UNCLUSTERED_EMBEDDINGS_WINDOWED
        ),
        "clustering.SQL_UNCLUSTERED_EMBEDDINGS": clustering.SQL_UNCLUSTERED_EMBEDDINGS,
        "scheduler.SQL_ACTIVE_TOPICS_PRIORITIZED": scheduler.SQL_ACTIVE_TOPICS_PRIORITIZED,
        "scheduler.SQL_TRACKER_CANDIDATES": scheduler.SQL_TRACKER_CANDIDATES,
        "reporter.SQL_FETCH_RAG_CHUNKS": reporter_db.SQL_FETCH_RAG_CHUNKS,
        "reporter.SQL_FETCH_TRACKER_RAG_CHUNKS": reporter_db.SQL_FETCH_TRACKER_RAG_CHUNKS,
    }


def test_predicate_is_the_null_offset() -> None:
    assert SQL_TRANSLATION_COMPLETE == "translation_pending_from IS NULL"


@pytest.mark.parametrize("name", sorted(_gated()))
def test_reader_applies_the_gate(name: str) -> None:
    sql = _gated()[name]
    assert SQL_TRANSLATION_COMPLETE in sql, f"{name} reads items still being translated"


def test_near_duplicate_detection_reads_the_gated_clustering_input() -> None:
    from anveshak.analyst import clustering, dedup

    assert dedup.load_embeddings is clustering.load_embeddings
