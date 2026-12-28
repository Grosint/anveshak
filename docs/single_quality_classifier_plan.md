# Single quality classifier

Implements [ADR 0011](adr/0011-one-quality-verdict-decided-at-insert.md).
Read the ADR for why; this file is what to build and in what order.

Each session: read this file, state the step, run TDD on it.

## Target shape

```python
# sdk/anveshak/quality.py
class ContentOrigin(StrEnum):
    SCRAPED_PAGE = "scraped_page"  # web, rss: raw and clean text differ
    SOCIAL_POST = "social_post"    # telegram, youtube, x, bluesky, reddit, whatsapp
    TIPLINE = "tipline"            # exempt, a person sent it on purpose
    MEDIA = "media"                # exempt, the substance is the asset

@dataclass(frozen=True)
class QualityVerdict:
    quality: Literal["good", "low_quality"]
    gate: str      # too_short | paywall | nav_icon | unique_ratio | punctuation
                   # | ratio | passed | exempt_tipline | exempt_media
    ruleset: str   # f"{RULESET_VERSION}:{8-hex hash of the threshold values}"

def classify(raw_text: str, clean_text: str, *, origin: ContentOrigin) -> QualityVerdict: ...
```

Rule order, first match wins:

1. origin `TIPLINE` gives `good` / `exempt_tipline`; origin `MEDIA` gives `good` / `exempt_media`
2. `too_short`: fewer than `CONTENT_MIN_WORDS` words, counted by `anveshak.text.extract_words`
3. `paywall`: 3 or more paywall phrases in raw or clean text
4. `nav_icon`: 40 percent or more of words are icon or menu vocabulary
5. `unique_ratio`: unique-word ratio below `CONTENT_MIN_UNIQUE_WORD_RATIO`
6. `punctuation`: punctuation ratio above `CONTENT_MAX_PUNCTUATION_RATIO`
7. `ratio`: origin `SCRAPED_PAGE` only, clean text under 500 characters and under 8 percent of raw
8. otherwise `good` / `passed`

Rules 5 and 6 now run before the length waiver, so a long repeated menu can no longer pass on length alone.
The `bypass` gate disappears: the 500-character waiver only ever waived rule 7, and now says so.

`QualitySettings` lives in `sdk/anveshak/quality_settings.py`, following `sdk/anveshak/concern_settings.py`.
It reads the existing env names, so `.env` files keep working.
The 500-character waiver and the 8 percent ratio become settings too (rule 6 of AGENTS.md); they are module constants today.

A social post with an attached image or video passes origin `MEDIA`.
The writer knows whether it has media before it inserts the row.

## Schema change

Migration `002_quality_verdict`:

- add `quality_gate TEXT` and `quality_ruleset TEXT`
- backfill existing rows: `quality_gate = 'legacy'`, `quality_ruleset = '0:legacy'`
- set both NOT NULL
- drop the default on `content_quality`
- add a CHECK that `content_quality IN ('good', 'low_quality')`

The `legacy` ruleset is deliberately older than any real one, so step 9 reclassifies every row.

## Steps

### Phase 1: the classifier

1. Write `sdk/anveshak/quality.py` and `quality_settings.py` test-first.
   Port the existing rule tests from `tests/unit/test_content_quality.py` and the quality parts of `tests/unit/test_scraper_clean.py` into `tests/unit/test_quality_classifier.py`, keeping their fixtures.
   Add tests for origin exemptions, rule order, the ratio rule being scraped-page-only, and `ruleset` changing when any threshold changes.
2. Move `is_paywall_page` and `is_nav_icon_garbage` with their vocabularies into the SDK module.
   `rss.py` and `archive_backfill.py` use `is_paywall_page` to decide whether to keep a feed summary; they import it from the SDK.
   `_strip_nav_icon_prefix` stays in `clean.py`, since it cleans rather than judges, and imports the vocabulary from the SDK.
3. Calibrate on real data before wiring anything.
   Run `classify()` over every live row, with `clean_text` and the right origin, and report how many rows change verdict and by which gate.
   Expected: rules 5 and 6 newly reject a few long rows.
   Inspect every changed row by eye. A real article rejected by the punctuation rule is a threshold problem to fix here, not later.

Exit: classifier tests green; calibration report reviewed and every changed verdict explained.

### Phase 2: schema and writers

4. Write migration `002_quality_verdict`, then run it on the dev and test databases.
   Rebuild the images, because migration files are copied into containers, not mounted.
5. Add `apply_verdict(conn, item_id, verdict)` to the SDK.
   It is the only UPDATE of `content_quality`.
   Downgrade clears derived columns, deletes `extracted_entities` and `near_duplicates` rows, and unlinks the cluster.
   Upgrade enqueues `analyse_content`.
   Integration test against the test database for both directions.
6. Wire every writer:

   | Writer | Origin |
   |---|---|
   | `services/scraper/anveshak/scraper/derive.py` | `SCRAPED_PAGE` |
   | `services/social/anveshak/social/ingest.py` | `SOCIAL_POST`, or `MEDIA` when the item has media |
   | `services/api/anveshak/api/db/tipline.py` | `TIPLINE` |
   | `services/api/anveshak/api/db/vision.py` | `MEDIA` |
   | `services/vision/anveshak/vision/db/__init__.py` | `MEDIA` |
   | `scripts/test_multilingual_pipeline.py`, `scripts/test_analyst_models.py` | as their content |
   | all `scripts/seed_*.sql` | literal `'good'`, `'passed'`, current ruleset |

   Each writer increments a `content_quality_verdicts_total{origin, gate}` counter.
7. Add `tests/contracts/test_content_insert_quality_columns.py`.
   It scans every `INSERT INTO content_items` in `services/`, `sdk/` and `scripts/`, including `.sql` seeds, and fails if one omits `content_quality`, `quality_gate` or `quality_ruleset`.

Exit: every insert path writes a verdict; inserting without one fails in the test database; contract test green.

### Phase 3: the analyst trusts the verdict

8. `analyse_content` selects `content_quality` and `quality_gate` and returns before any work on `low_quality`.
   It logs `analyst.content_skipped_quality` with the stored gate and counts it on the existing metric.
   `SQL_ORPHANED_CONTENT` in `scheduler.py` excludes `low_quality`, or a skipped item is re-enqueued every sweep for an hour.

Exit: a `low_quality` row gets no embedding and no entities, proven by an integration test through the real job.

### Phase 4: reclassify and remove

9. Write `scripts/reclassify_quality.py`.
   It selects rows whose `quality_ruleset` differs from the current one, classifies them, and passes each through `apply_verdict()`.
   `--dry-run` prints the changes by gate.
   Run it on dev and confirm every row carries the current ruleset.
10. `scripts/reextract_content.py` replaces `SQL_MARK_LOW_QUALITY` with `apply_verdict()`.
11. Delete the old code, listed below.
12. Expose `quality_gate` in the content API response next to `content_quality`, regenerate `frontend/src/api/generated/schema.ts`, and show the gate where hidden items appear with `include_low_quality`.

Exit: nothing in the removal list has a remaining reference; `make test-ci` green.

### Phase 5: docs

13. Append architectural rule 13 to `AGENTS.md`: one quality verdict, decided at insert by `anveshak.quality.classify`, changed only through `apply_verdict`.
14. Update `docs/architecture.md`, `.agents/skills/content-quality/SKILL.md`, and the learned notes that describe the two-classifier world: `quality-ratio-bypass-on-length.md`, `quality-gate-unicode-ranges.md`.
    Record a new learned note for the failure: a persisted verdict nobody downstream reads.
15. Set ADR 0011 to Accepted.

## Removal list

| Remove | Replaced by |
|---|---|
| `services/analyst/anveshak/analyst/content_quality.py` | `sdk/anveshak/quality.py` |
| `score_content_quality`, `_MIN_QUALITY_RATIO`, `_RATIO_BYPASS_MIN_CHARS` in `scraper/clean.py` | `classify()` and `QualitySettings` |
| `is_paywall_page`, `_PAYWALL_*`, `is_nav_icon_garbage`, `_NAV_ICON_*` in `scraper/clean.py` | moved to the SDK |
| `content_min_words` in `scraper/settings.py` | `QualitySettings` |
| `content_min_words`, `content_min_unique_word_ratio`, `content_max_punctuation_ratio` in `analyst/settings.py` | `QualitySettings` |
| `CONTENT_*` quality vars in the analyst's compose `environment:` block | forwarded to the services that classify: scraper, social, api, vision |
| equality invariant in `tests/unit/test_word_counter.py` | nothing, one copy remains |
| `tests/unit/test_content_quality.py`, quality tests in `test_scraper_clean.py` | `tests/unit/test_quality_classifier.py` |
| `is_quality_content` mocks in `test_analyst_jobs.py`, `test_jobs_engine_c.py`, `test_engine_c_*.py`, `test_analyse_content_enqueue_idempotent.py`, `tests/integration/test_error_paths.py` | rows carrying `content_quality` |
| `scripts/backfill_quality_and_titles.py` | `scripts/reclassify_quality.py` |
| `SQL_MARK_LOW_QUALITY` in `scripts/reextract_content.py` | `apply_verdict()` |
| `DEFAULT 'good'` on `content_items.content_quality` | the writer's verdict |

After step 11, grep every removed symbol; zero hits outside this plan and the ADR.

## Test matrix

| Layer | What it proves |
|---|---|
| unit | each rule, rule order, origin exemptions, ratio rule scraped-only, ruleset changes with thresholds |
| unit | Hindi, Arabic and CJK pass `too_short` at the same word floor as English |
| unit | every writer passes the right origin |
| contract | every `INSERT INTO content_items` writes the three columns |
| integration | insert without a verdict fails |
| integration | `apply_verdict` downgrade clears derived data and entities; upgrade enqueues analysis |
| integration | `analyse_content` on a `low_quality` row writes nothing |
| integration | orphan sweep does not pick up `low_quality` rows |
| live | calibration report before wiring; reclassify dry-run after |

## Risk register

| Risk | Mitigation |
|---|---|
| Punctuation or unique-word rule rejects real articles once it decides visibility, not just embedding | step 3 calibrates on live rows before anything is wired |
| A writer added later skips `classify()` | NOT NULL with no default fails the insert; contract test fails the build |
| Social image post with a short caption hidden | origin `MEDIA` when media is attached |
| Threshold tuned in `.env` but old rows keep old verdicts | `quality_ruleset` includes the threshold hash; reclassify finds them |
| Downgrade leaves derived data behind, as re-extract did | `apply_verdict` is the only path, and its integration test checks entities and near-duplicates |
| Seeds break on a fresh database | seeds are in the step 6 table and covered by the contract test |
| Migration runs zero files in a running container | step 4 rebuilds images and migrates the test database too |

## Out of scope

- A rule that detects whole-page clutter. It goes into `classify()` once this lands; see [the page clutter rule plan](page_clutter_rule_plan.md).
- Live-blog pages that cover many stories and change every poll.
- `signals.evidence` stored as a JSON string rather than an object, written by about 10 analyst modules through `json.dumps`.
