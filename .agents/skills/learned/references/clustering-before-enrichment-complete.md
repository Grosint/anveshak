# Clustering An Item Before Its Enrichment Is Complete

## Pattern

When an item's enrichment is finished across several jobs, record that it is still in progress on the row, and hold it out of every reader that clusters, counts or quotes it until the last job clears the marker.
Readers apply one shared predicate rather than each inventing its own.

In this repository the marker is `content_items.translation_pending_from`, the source offset the next translation chunk starts at.
The predicate is `anveshak.quality_db.SQL_TRANSLATION_COMPLETE`, and `tests/contracts/test_translation_complete_gate.py` lists every reader that must apply it.

## When it applies

Any enrichment too slow for one job and split across a chain of them: chunked translation, a second NER pass, a media download that adds OCR text.
It applies the moment a later job can add entities, text or identifiers to an item that earlier jobs have already made readable.

## Why

Clustering is not repeated for an item once it has a cluster.
An item clustered on its first chunk keeps that cluster after the rest of its entities arrive, and its entity MinHash was taken over a fraction of them.
A signal counted it toward a threshold on that cluster, and RAG quoted half a translation into a report, which is immutable once generated (rule 4).

Measured on 2026-11-17: `TRANSLATION_MAX_CHARS=1500` left 78% of the text of live BBC Hindi items untranslated.
Translating the rest inside `analyse_content` was not possible, since a median item needs about 290s and the largest about 1165s against a 300s job timeout.
So the rest is translated a chunk per `translate_chunk` job, and the item is clustered once, on all its entities, when the last chunk lands.

## The chain itself

- Each chunk is a compare-and-set on the offset it was enqueued for, so a duplicate run inserts nothing.
- A verdict downgrade clears the marker, so a queued chunk finds nothing to do.
- Every path to completion recomputes the fingerprint: the last chunk, an abandoned chunk, and the sweep giving up on one that never finished.
- A failure completes the item with what it has, rather than leaving it held out forever.

## Anti-pattern

- Writing the enrichment as it arrives and letting the next clustering pass pick the item up: it is clustered on the first chunk.
- A per-reader filter written ad hoc: the reader added next year forgets it, and nothing fails.
- A pending marker with no sweep: one lost enqueue holds the item out of every reader with no error.
