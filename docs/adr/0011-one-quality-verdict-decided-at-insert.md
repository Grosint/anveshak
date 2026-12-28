# ADR 0011: One quality verdict, decided once at insert

- Status: Accepted
- Date: 2026-11-16

## Context

Two classifiers decide whether a content item is usable, and they disagree.

The scraper's `score_content_quality()` in `services/scraper/anveshak/scraper/clean.py` checks word count, paywall phrases, nav-icon vocabulary and the clean-to-raw ratio.
Its verdict is the only one persisted, as `content_items.content_quality`.
The analyst's `is_quality_content()` in `services/analyst/anveshak/analyst/content_quality.py` checks word count, unique-word ratio and punctuation ratio.
Its verdict skips embedding and is then discarded.
The two share only the word counter and a minimum-word setting duplicated in two `settings.py` files, held equal by an invariant test.

Three consequences were observed on live data on 2026-11-16.

The analyst never reads `content_quality`.
Of 609 items marked `low_quality`, 578 had embeddings and between them carried 84,034 extracted entities, almost all of it menu and footer text.
Every reader that does not filter on `content_quality` received that text, and about 20 modules that query `content_items` do not filter.

An item the analyst rejects stays `good` in the database.
Every SQL filter on `content_quality` lets it through.

Only the scraper classifies.
`services/social/anveshak/social/ingest.py`, `services/api/anveshak/api/db/tipline.py`, `services/api/anveshak/api/db/vision.py` and `services/vision/anveshak/vision/db/__init__.py` insert without the column, and the column default `'good'` fills it in.
For social content the analyst's discarded verdict is the only protection there is.

The gate that decided a verdict is computed by both classifiers and persisted by neither, so an analyst cannot see why an item is hidden.

## Decision

**One classifier, in the SDK.**

`sdk/anveshak/quality.py` exposes `classify(raw_text, clean_text, *, origin) -> QualityVerdict`.
`QualityVerdict` is a frozen dataclass of `quality`, `gate` and `ruleset`.
It holds every rule both current classifiers hold, and their thresholds live in one `QualitySettings` in the SDK.
Neither service keeps a classifier of its own.

**The verdict is decided at insert, on every path, and the database refuses a row without one.**

Every writer of `content_items` calls `classify()` and writes `content_quality`, `quality_gate` and `quality_ruleset`.
The column default `'good'` is dropped and the columns are NOT NULL, so a writer that forgets fails at insert instead of defaulting to usable.
A contract test scans every `INSERT INTO content_items` and fails on one that omits the three columns.

Classifying in the analyst instead, which every item passes through, was rejected.
It leaves a window between insert and analysis in which the row reads as `good`, and an item that is never analysed stays `good` forever.

**The analyst trusts the verdict and derives nothing from a `low_quality` item.**

`analyse_content` refuses a `low_quality` row before embedding, translation, entity extraction or scoring.
A reader of embeddings or entities is then clean by construction, rather than clean only if it remembered a filter.
The per-reader `content_quality` filters stay as defence in depth for readers of the row itself.

**A verdict changes in one place.**

`apply_verdict()` is the only code that updates `content_quality` on an existing row.
A change to `low_quality` clears everything derived from the text: embedding, translation, relevance, entity MinHash, stance, hostility, the cluster link, extracted entities and near-duplicate pairs.
A change to `good` enqueues `analyse_content`.

**The verdict records the rules it was decided under.**

`quality_ruleset` identifies the rule code version and the threshold values, in the spirit of ADR 0009.
When either changes, a reclassify script finds the rows decided under an older ruleset and passes each through `apply_verdict()`.

**A human submission and a media item are classified, not filtered.**

A tipline tip is sent on purpose by a person, and a short one is still a tip.
An item carrying media has its substance in the image or video, not in a caption.
Both receive `good` with gate `exempt_tipline` or `exempt_media`, so the exemption is recorded rather than implicit.

**The clean-to-raw ratio applies only where the two differ.**

Only a scraped page has a raw text distinct from its clean text.
The ratio rule runs for origin `scraped_page` and nowhere else, rather than inventing a ratio for a social post.

## Consequences

An item that fails the unique-word or punctuation rule is now hidden from analyst views by default, where today it is listed while never being embedded.
The existing `include_low_quality` toggle on the topic content route shows it, with its gate.

Every seed SQL file must write the three columns, because the default is gone.

Removing a classifier removes the invariant test that kept two copies of `content_min_words` equal, along with one of the copies.

A rule added later, such as one that detects whole-page clutter, is added in one function and reaches every insert path at once.

Calibrating on the 514 live rows before wiring anything found that a whole-text unique-word ratio rejected 37 real long articles, because the ratio of any text sinks as the text grows.
The analyst had already refused to embed all 37.
The ratio is therefore averaged over 100-word windows, a threshold of its own, and with it no live row changed verdict.

A verdict a script sets from what the text cannot show, a page that is gone or text that duplicates another row, carries the ruleset `override`.
The reclassify script leaves those rows alone, since running the rules again would resurface a known duplicate.
