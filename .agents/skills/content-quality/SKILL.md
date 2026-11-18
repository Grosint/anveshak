---
name: content-quality
description: "Content ingest quality and relevance filtering. Covers quality gates at every consumption point, unicode-aware word counting for Devanagari/Arabic/CJK, topic relevance gates before clustering, per-topic threshold auto-calibration, RSS paywall validation, credibility flow, and NLP results in labels JSONB. Use when working on scraping, ingest, content filtering, relevance thresholds, or quality scoring."
---

# Content Quality & Relevance Filtering

15 learned instincts. All content processing pipelines, incl. language detection + NLP enrichment.

## One Verdict, Decided at Insert (ADR 0011, AGENTS.md rule 13)

- Every writer of `content_items` calls `anveshak.quality.classify(raw, clean, origin=...)`
  and writes `content_quality`, `quality_gate`, `quality_ruleset`. NOT NULL, no default.
  A new insert path without them fails the insert and `tests/contracts/test_content_insert_quality_columns.py`.
- Origin decides the rules: `scraped_page` gets the clean/raw ratio rule, `social_post` does not,
  `tipline` and `media` are exempt with the exemption recorded as the gate.
- The analyst trusts the stored verdict: `analyse_content` derives nothing from `low_quality`.
  Never add a second classifier in a later stage.
- Change a stored verdict only through `anveshak.quality_db.apply_verdict`; it clears derived data
  on a downgrade and enqueues analysis on an upgrade. After a threshold change, run
  `scripts/reclassify_quality.py --dry-run`, then without it.
- A new rule goes in `classify()` and bumps `RULESET_VERSION`; a new threshold goes in `QualitySettings`
  and the `x-quality-env` compose anchor.
- Calibrate a rule on live rows before it decides visibility: a whole-text unique-word ratio
  rejected 37 of 514 real articles, because the ratio of any text sinks as it grows.
  See: `.agents/skills/learned/references/persisted-verdict-nobody-downstream-reads.md`

## Quality Gates — Apply Everywhere

- Quality signal computed → apply filter at EVERY consumption point, not one
  Checklist: SQL query → API response → clustering input → RAG context → report display
  `WHERE quality IS NULL OR quality >= threshold` for backward compat with pre-migration rows
  See: `.agents/skills/learned/references/quality-gate-all-consumers.md`

## Unicode-Aware Word Counting

- Word-counting regex must cover all scripts:
  Latin `\w+`, Devanagari `[\u0900-\u097f]+`, Arabic `[\u0600-\u06ff]+`,
  CJK `[\u4e00-\u9fff]+`, Cyrillic `[\u0400-\u04ff]+`
  Missing ranges silently drop content (zero words → filtered out)
  See: `.agents/skills/learned/references/quality-gate-unicode-ranges.md`

## Topic Relevance Gate

- After embedding, compute cosine similarity against topic query embedding
  Filter off-topic BEFORE clustering (not after)
  Threshold calibration: plot similarity histogram, set gate at valley
  Default: `TOPIC_RELEVANCE_THRESHOLD=0.35`
  See: `.agents/skills/learned/references/post-embedding-relevance-gate.md`

## Article Extraction - Story, Not Page

- Crawl4AI fetches, trafilatura extracts from the rendered HTML (`extract_article()` in `fetch.py`).
  Crawl4AI `raw_markdown` is the whole page and is never stored: its menus and footers made embeddings encode site layout, so clusters formed per outlet and signals never fired.
  Titles come from page metadata, not the first body line, which is often a menu label such as `_Sections_`.
  See: `.agents/skills/learned/references/whole-page-markdown-clusters-by-outlet.md`

## Language Detection Independence

- `detect_language()` must return real detected language, not filter by downstream model support (spaCy, NLLB)
  Filtering on model availability silently drops content, no log
  Detection and processing separate concerns — detect always, process if possible
  See: `.agents/skills/learned/references/detect-language-must-not-gatekeep.md`

## Pipeline Data Threading — Never Skip a Stage

- Topic content queries must include BOTH `topic_id = $1` AND
  `id IN (SELECT content_item_id FROM topic_content_items WHERE topic_id = $1)`.
  Backfilled items invisible if only first path used.
  See: `.agents/skills/learned/references/cross-topic-join-table-queries.md`

- ARQ child jobs enqueued from parent job (not scheduler) with
  scope: `if clusters: enqueue("label_clusters", topic_id)`. Prevents empty
  enqueues, ensures parent output exists before child runs.
  See: `.agents/skills/learned/references/causal-arq-job-chaining.md`

## Credibility Flows Through the Pipeline

- `credibility_score_at_capture` set at scrape/ingest time, NEVER updated
- RAG context filters by `credibility_min` — low-credibility chunks excluded from report prompts
- Report `source_snapshot` captures scores at gen time for audit
- Source later downgraded → `report_source_warnings` inserted — report immutable (CLAUDE.md rule 4)

## Per-Topic Relevance Auto-Calibration

- Global threshold fails for mixed-breadth topics (IOR median 0.14 vs LAC 0.26)
  Cutoff = median + k * 1.4826 * MAD of the topic's scores, capped at the 0.35 default, floored at 0.08
  Never a percentile: that passes a fixed share, and on a narrow topic fed by general news it passes junk
  Skips, with a logged reason, topics with < 20 scored items or zero spread
  Measure scoring changes with `scripts/eval_relevance.py` before keeping them
  Runs startup + every 6h in analyst-scheduler; `topics.topic_relevance_threshold` column
  Global default (0.35) fallback for topics without enough data
  See: `.agents/skills/learned/references/per-topic-relevance-auto-calibration.md`

## URL-Level Deduplication

- In-memory URL set per scrape job skips duplicate media downloads
  Redis URL dedup: SHA-256 key, 24h TTL, fail-open on Redis errors
  Mark URL seen AFTER successful insert (not before fetch) — avoids missing content on retry
  See: `.agents/skills/learned/references/redis-url-dedup-sha256-ttl.md`, `.agents/skills/learned/references/url-level-media-dedup.md`

## RSS/Web Paywall Validation

- Fetching full article from RSS: validate content BEFORE replacing summary
  Count paywall indicators ("subscribe", "premium content", "sign in to read")
  Paywall detected → keep RSS summary, mark source "degraded" (not "down")
  Waive the clean/raw ratio rule if `clean_text >= 500 chars` (HTML-heavy sites hit 0.06-0.12 on real articles)
  The waiver waives that rule only: every other rule still runs, so a long paywall page or repeated menu is still rejected
  Below 500 chars the ratio check is useful (short text from heavy page = likely nav fragment)
  See: `.agents/skills/learned/references/rss-fetch-paywall-validation.md`, `.agents/skills/learned/references/quality-ratio-bypass-on-length.md`
- A feed body past a minimum length is not the article: outlets put 200-260 char teasers in feeds
  Feed bar (`rss_feed_full_text_min_chars`, 1000) sits above the fetched-body bar (`rss_full_text_min_chars`, 200)
  A fetched body must also beat the feed body; `labels.body_source` records `page` or `feed`
  See: `.agents/skills/learned/references/feed-summary-over-minimum-is-not-the-article.md`

## NLP Results in Labels JSONB

- Sentiment + keywords stored in `content_items.labels` JSONB (not separate columns)
  Thread through CTE UNION ALL + DISTINCT ON dedup for API surfacing
  Post-process in Python to extract sentiment/keywords from labels dict
  See: `.agents/skills/learned/references/nlp-results-in-jsonb-labels.md`, `.agents/skills/learned/references/jsonb-labels-api-surfacing.md`

- The criterion, when adding a new enrichment: how is it read?
  Read one row at a time, alongside that row's other metadata, goes in `labels`.
  Aggregated across the table (`GROUP BY` a day, `AVG` over a topic) goes in a column,
  because per-row JSONB extraction cannot use a plain btree index and does not hold at that scale.
- `content_items.stance` and `content_items.hostility` are the exception on record.
  The Sentiment Timeline aggregates both per day across the whole content table.
  Both are constrained in the schema: stance to a closed set, hostility to 0.0 through 1.0.
  See `content_items` in `services/api/migrations/versions/001_initial_schema.py` and `docs/narrative_detection_plan.md`.

## Content Enrichment at Ingest Time

- Detect language at scrape time (`detect_language(clean_text)`) — not hardcoded "en"
- Classify content quality at insert, on every write path, with `anveshak.quality.classify`
- Compute `content_hash` (SHA-256) and `clean_hash` at scrape time for dedup
- Extract title at scrape time for display