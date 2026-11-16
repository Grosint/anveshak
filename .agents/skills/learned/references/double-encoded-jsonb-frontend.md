---
name: double-encoded-jsonb-frontend
description: A JSONB value that reaches a reader as a string was serialised twice by its writer; fix the writer, never unwrap at the reader
type: pitfall
---

# Double-encoded JSONB

## Problem
Every service pool registers a codec that serialises a jsonb parameter.
A writer that also calls `json.dumps` or `model_dump_json()` serialises it twice, and Postgres stores a JSON string scalar, `'"{...}"'`.
Postgres accepts it, so nothing fails, but `labels->>'key'` returns NULL.
Every query keyed on a field of the value silently matches nothing.

## Where it bit us
- 2026-11-16: the identifier signal dedup on `evidence->>'identifier_cluster_id'` never matched, so one handle fired 53 duplicate signals in a day.
  The same bug emptied the sentiment, keyword and actor panels and blinded template, manufactured-narrative and situation logic.
- Earlier: the audit modal showed single characters, and report PDFs crashed in Jinja2.
  Both were patched with reader-side unwraps, which hid the writer bug instead of fixing it.
- Tests missed it because the fixtures opened raw pools with no codec, where `json.dumps` is correct.

## Rule
Bind the object: a dict, a list, or `model_dump(mode="json")`.
The codec in `sdk/anveshak/db.py` refuses a `str`, and every `labels` and `evidence` column has `CHECK (jsonb_typeof(col) = 'object')`.
Readers take the decoded value as it is.
Open every pool through `create_db_pool` so tests run on the production codec.
See ADR 0012.
