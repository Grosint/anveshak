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

SQL_UNCLUSTERED_IDENTIFIERS applies the gate too, though identifiers are read
from the whole source text in analyse_content and are complete before the first
chunk is. It reads the items clustering reads, through cluster_eligible_predicate,
so an identifier signal counts only what a narrative signal would; a half item
is postponed until its last chunk lands, not lost.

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
        "scheduler.SQL_UNCLUSTERED_IDENTIFIERS": scheduler.SQL_UNCLUSTERED_IDENTIFIERS,
        "reporter.SQL_FETCH_RAG_CHUNKS": reporter_db.SQL_FETCH_RAG_CHUNKS,
        "reporter.SQL_FETCH_TRACKER_RAG_CHUNKS": reporter_db.SQL_FETCH_TRACKER_RAG_CHUNKS,
        # A report is immutable once generated (rule 4), so its entity, map,
        # evidence and source-brief sections must not snapshot a half item
        # that its RAG and cluster sections leave out.
        "reporter.SQL_FETCH_TOPIC_LOCATION_ENTITIES": (
            reporter_db.SQL_FETCH_TOPIC_LOCATION_ENTITIES
        ),
        "reporter.SQL_REPORT_ENTITIES": reporter_db.SQL_REPORT_ENTITIES,
        "reporter.SQL_REPORT_EVIDENCE_ITEMS": reporter_db.SQL_REPORT_EVIDENCE_ITEMS,
        "reporter.SQL_SOURCE_CONTENT_FOR_BRIEF": reporter_db.SQL_SOURCE_CONTENT_FOR_BRIEF,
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
