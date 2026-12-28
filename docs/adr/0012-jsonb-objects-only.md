# ADR 0012: JSONB parameters are objects, never JSON text

- Status: Accepted
- Date: 2026-11-16

## Context

The `identifier_convergence` signal for one Telegram handle fired every five minutes, 53 copies in one day.
The 24h dedup looks for an earlier signal with `evidence->>'identifier_cluster_id' = $1`, and that expression returned NULL for every row.

Every service pool registered a JSONB codec whose encoder is `json.dumps`, in `sdk/anveshak/db.py` and again in `services/api/anveshak/api/db/pool.py`.
About 50 write sites also called `json.dumps`, or `model_dump_json()`, before binding the value.
The value was serialised twice, and Postgres stored a JSON string scalar, `'"{...}"'`, instead of an object.
Postgres accepts that without complaint, so nothing failed.
Where a writer then merged into such a value with `||`, Postgres built an array of the string and the new object.

A survey of the live database on 2026-11-16 found string scalars in every row of `content_items.labels`, `extracted_entities.labels`, `signals.evidence`, `situations.labels`, `candidate_topics`, `discovered_sources`, `sources.labels` and `topics.labels`.
Everything keyed on a field of those values failed silently: template signal detection and its dedup, manufactured-narrative detection, the new-evidence suppression in `signal_writer.py`, situation evidence and timeline, the mobilisation `stated_date`, the sentiment, keyword, actor and engagement panels, report sections, and signal card bodies.

Readers had grown workarounds instead: `isinstance(value, str)` unwrap branches, `::text` casts followed by `json.loads`, and a frontend helper that parsed strings.
`tests/unit/test_latent_bugs.py` even required the `isinstance(str)` guard.

The test suite never caught it.
The integration `db_pool` fixture and the scripts opened raw asyncpg pools with no codec, where `json.dumps` is the correct thing to pass.
Tests and production ran on different JSONB contracts.

## Decision

**One JSONB contract: Python objects in, Python objects out.**

A json or jsonb parameter is the dict or list itself.
The codec serialises it once on the way in and decodes it on the way out.
No writer calls `json.dumps` or `model_dump_json()` on a value bound to a jsonb parameter; a Pydantic model is bound as `model_dump(mode="json")`.
No reader unwraps a string or casts a jsonb column to `::text` to parse it.

**The codec refuses a string.**

`encode_json` in `sdk/anveshak/db.py` raises `TypeError("jsonb parameter is pre-serialised JSON; pass the object")` for a `str`.
No column in the schema holds a bare string scalar, so the refusal costs nothing legitimate, and it turns a silent corruption into a failure at the call site.

**One pool, one codec, for every process.**

`create_db_pool` in `sdk/anveshak/db.py` is the only place a pool is created.
The API pool, the scripts, the benchmark and the test fixtures all go through it, so tests run on the production contract.
`tests/contracts/test_single_db_pool.py` fails on an `asyncpg.create_pool` or `asyncpg.connect` anywhere else, except an explicit allowlist with a reason per entry.

**The database refuses a string where an object belongs.**

Migration `003_jsonb_objects` adds `CHECK (jsonb_typeof(col) = 'object')` to every `labels` and `evidence` column.
This backs architectural rule 2 at the database level, for writers that bypass the pool or the codec.
A table added later must carry the same check; `tests/integration/test_jsonb_objects_migration.py` fails on a `labels` or `evidence` column without one.

**Existing rows are repaired, once.**

The migration unwraps string scalars in every jsonb column, found through `information_schema` rather than a hand list.
In `labels` and `evidence` columns it also folds `||`-built arrays into one object, later elements winning.
Real array columns such as `situations.name_history` are unwrapped but never folded.
It dismisses the duplicate identifier signals, keeping the first per identifier cluster in each 24h window, touching only status `new`, and audit-logging each dismissal.
The repair has no downgrade: the double-encoded form held nothing the repaired form lacks.

## Consequences

A writer that serialises a jsonb value fails loudly in every environment, including unit tests that use a real pool.
Unit tests that mock the pool cannot see the codec; the static pin in `tests/unit/test_latent_bugs.py` covers them by forbidding `json.dumps` and `json.loads` around jsonb values in service code.

Every query keyed on a field of `labels` or `evidence` starts matching rows it silently missed before.
Panels that were empty populate, and template, manufactured-narrative and situation logic sees evidence it never saw.
Signal volume can change as a result, and the first cycles after deployment are worth watching.

Deploy in this order: stop the application services, run migration 003, then start the new images.
Old code still double-encodes, so its inserts fail the new CHECK the moment the migration commits.
New code no longer unwraps strings, so it must not read rows the migration has not repaired.
A code rollback therefore needs `alembic downgrade 002` first, and the old code then writes string scalars again.

The CHECK covers `labels` and `evidence` only, the two columns every table shares and every query keys on.
Other object-valued columns (`audit_trail.details`, `source_assessments.stats`, `reports.source_snapshot` and the like) rely on the codec, which refuses a str on every pool.
A writer that bypasses the pool can still store a string there; extend the CHECK if one ever does.
