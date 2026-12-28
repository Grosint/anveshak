# Anveshak — Tuning History & Parameter Rationale

This file records every parameter change, why it was made, and the evidence behind it.
**Check this file before suggesting parameter changes** — if a value was already tuned,
the rationale explains why it was set to its current value and what went wrong before.

---

## How to read this file

Each entry has:
- **Parameter**: the setting name and where it lives
- **Change**: old value → new value
- **Date**: when the change was made
- **Evidence**: what data drove the decision (query results, pipeline health output)
- **Rationale**: why this value, not another
- **Revert risk**: what would go wrong if someone reverts to the old value

---

## Content Quality Gate — Ratio Threshold

**Parameter:** `content_min_clean_ratio` (`CONTENT_MIN_CLEAN_RATIO`) in `sdk/anveshak/quality_settings.py`, rule 7 of `anveshak.quality.classify`.
Until ADR 0011 (2026-11-16) it was the constant `_MIN_QUALITY_RATIO` in `services/scraper/anveshak/scraper/clean.py`.
**Change:** 0.15 → **0.08**
**Date:** 2026-05-26

**Evidence:**
- Pipeline health showed 53.3% of all content marked `low_quality` (3,164 of 5,939 items)
- The ratio gate (`clean_text / raw_text < 0.15`) was responsible for 62.5% of all rejections (1,978 items)
- 1,373 items in the 0.10–0.15 ratio band were a mix of real articles and garbage
- Real defence content from idrw.org (ratio 0.10, 2.2KB clean text about Indian Army SPAD-GMS procurement) was being falsely rejected
- Modern news sites serve 20–90KB of HTML for a 3–5KB article — ratio of 0.10–0.14 is normal for real articles on HTML-heavy sites

**Rationale:**
- 0.08 rescues real articles from HTML-heavy sites while still catching pure boilerplate (ratio < 0.05 = 138 items, nearly all garbage)
- Items in 0.05–0.08 band (467 items) are mostly category/index pages — safe to reject
- Combined with the 500-char length bypass (see below), this catches the right things

**Revert risk:** Setting back to 0.15 would re-reject ~1,373 items including real defence/intelligence articles from sites like idrw.org, NDTV article pages, and Deccan Chronicle articles. Topics like OCTOPUS would go back to 93.7% rejection rate.

---

## Content Quality Gate — Ratio Bypass for Long Text

**Parameter:** `content_ratio_waiver_min_chars` (`CONTENT_RATIO_WAIVER_MIN_CHARS`) in `sdk/anveshak/quality_settings.py`, rule 7 of `anveshak.quality.classify`.
Until ADR 0011 (2026-11-16) it was the constant `_RATIO_BYPASS_MIN_CHARS` in `services/scraper/anveshak/scraper/clean.py`, and it returned early, waiving every later check.
It now waives the ratio rule only; see the unique-word window entry below.
**Change:** (new parameter) → **500**
**Date:** 2026-05-26

**Evidence:**
- Some real articles from extremely HTML-heavy sites have ratios below 0.08 but clean_text of 2–5KB
- The ratio check is a proxy for "is this a real article?" — but if we have 500+ chars of clean text, that's already a substantial article regardless of how bloated the raw HTML was
- The bypass fires AFTER the paywall and nav-icon gates — a 500-char paywall page is still rejected

**Rationale:**
- 500 chars is roughly 3–4 paragraphs of text — definitely an article, not a nav page
- The paywall gate (3+ indicator phrases) and nav-icon gate (40% icon vocabulary) still protect against long garbage pages
- Without this bypass, sites like Al Jazeera (ratio 0.06 due to massive JS bundles) would lose real articles even at the 0.08 threshold

**Revert risk:** Removing this bypass would re-reject articles from sites with extreme HTML-to-content ratios, even those with substantial clean text.

---

## Content Quality Gate - Unique-Word Ratio Window

**Parameter:** `content_unique_ratio_window_words` (`CONTENT_UNIQUE_RATIO_WINDOW_WORDS`) in `sdk/anveshak/quality_settings.py`, rule 5 of `anveshak.quality.classify`
**Change:** whole text → **mean over 100-word windows**
**Date:** 2026-11-16

**Evidence:**
- ADR 0011 merged the analyst's classifier into one that decides visibility at insert, and step 3 of its plan calibrated it on the 514 live rows before wiring anything.
- A whole-text unique-word ratio below 0.4 rejected 37 of them, at 0.23 to 0.40, and every one was a real long article: mostly Hindi BBC pieces of 1,000 to 3,300 words, plus long Indian Express, NDTV and The Hindu articles.
- The old analyst gate had already refused to embed all 37, so they never reached clustering.
- Over 100-word windows the same 514 rows measured 0.49 or more, a 20-item menu repeated down a page 0.20, and an 8-item menu 0.08.

**Rationale:**
- Over a whole text the ratio falls as the text grows, because function words recur, so it rejects any article that is long enough.
- A fixed window makes the ratio comparable across lengths; a text no longer than one window is measured whole, as before.
- 100 words leaves a margin both ways at the unchanged 0.4 threshold: real text at 0.49 and up, repeated menus at 0.20 and down.

**Revert risk:** Back to a whole-text ratio, every long article is stored as `low_quality` at insert and hidden from analysts, not only left unembedded.

---

## Scraper — Max Links Per Page

**Parameter:** `scraper_max_links_per_page` in `services/scraper/anveshak/scraper/settings.py`
**Change:** 5 → **100**
**Date:** 2026-05-26

**Evidence:**
- With 5 links, the scraper was missing 90%+ of articles from each web source page
- For OSINT, every missed article is a potential missed corroboration for the signal engine
- A homepage typically has 50–200 article links — 5 captures only the first few

**Rationale:**
- 100 captures the vast majority of articles on any section/homepage
- Combined with Redis URL tracking (24h TTL), steady-state fetches are only ~15–20 new articles per cycle (the rest are skipped as already-seen)
- Combined with per-domain rate limiting (1.5s ± 0.5s), 100 links take ~2.5 min per source — well within the job timeout

**Revert risk:** Dropping back to 5 would miss 90%+ of articles from web sources. Signal engine would miss corroboration from articles that were never scraped.

---

## Scraper — Per-Domain Rate Limiting

**Parameter:** `scraper_per_domain_delay_s` in `services/scraper/anveshak/scraper/settings.py`
**Change:** (new parameter) → **1.5**
**Date:** 2026-05-26

**Parameter:** `scraper_per_domain_jitter_s` → **0.5**

**Evidence:**
- At 100 links per source without rate limiting, 100 rapid requests to the same domain would trigger WAF/CDN blocks (Cloudflare, Akamai → 403, CAPTCHA)
- News sites like NDTV, The Hindu typically rate-limit at ~50 requests/min from the same IP

**Rationale:**
- 1.5s base delay + 0.5s jitter = 1.0–2.0s between requests to same domain
- Different domains run in parallel (no cross-domain delay)
- At 1.5s average, 100 links = ~2.5 min per source — well within the 5-min job timeout
- Jitter makes the request pattern less robotic, reducing detection risk

**Revert risk:** Removing rate limiting with 100 links/page would cause immediate WAF blocks on major news sites.

---

## Scraper — URL-Seen Tracking

**Parameter:** `scraper_url_seen_ttl_s` in `services/scraper/anveshak/scraper/settings.py`
**Change:** (new parameter) → **86400** (24 hours)
**Date:** 2026-05-26

**Evidence:**
- Without URL tracking, the scraper re-fetched the same article URLs every cycle
- Deccan Chronicle homepage was fetched 370 times — content_hash dedup prevented duplicate DB rows but the HTTP request still happened every time
- With 100 links/page × 39 sources = 3,900 potential fetches per cycle — most are redundant

**Rationale:**
- 24h TTL: articles change rarely after publication. 24h covers multiple scrape cycles without risk of missing updates
- Redis key pattern `scraper:seen:{sha256(url)}` with auto-expiry — no manual cleanup needed
- Fail-open design: if Redis is down, URLs are fetched normally (no silent content loss)
- Steady-state reduction: ~85% fewer HTTP requests per cycle

**Revert risk:** Disabling URL tracking would cause 3,900 HTTP requests per cycle instead of ~585. Increases network load, risk of rate limiting, and Redis enqueue pressure.

---

## Scraper — Don't Store Source Page as Content

**Parameter:** Architectural change in `_process()` in `services/scraper/anveshak/scraper/jobs.py`
**Change:** Source URL content stored as content_item → Source URL used for link discovery only
**Date:** 2026-05-26

**Evidence:**
- Homepage content was being stored as content_items: Deccan Chronicle 370 times, The Hindu 326 times, NDTV 136 times, ToI 121 times
- These homepage items passed quality gates (especially after the ratio threshold change) and entered clustering, producing garbage clusters
- The source URL was fetched twice: once via Crawl4AI (for content), then again via httpx (for link extraction)

**Rationale:**
- When `scraper_follow_links=True`, the source URL is an index/discovery page, not an article — storing it is always wrong
- When `scraper_follow_links=False`, the source URL IS the article — existing behavior preserved
- Single httpx fetch for link discovery eliminates the redundant Crawl4AI fetch

**Revert risk:** Re-storing source pages would flood the pipeline with homepage garbage. With the 100-link cap, this would be less impactful than before (homepage is 1 item vs 100 articles), but it's still useless content that wastes embedding/clustering resources.

---

## Source Configuration — Homepage URLs to RSS Feeds

**Change:** Multiple web sources converted to RSS feeds
**Date:** 2026-05-26

| Source | Before | After |
|--------|--------|-------|
| Deccan Chronicle (×2) | `deccanchronicle.com` (web) | `deccanchronicle.com/feeds.xml` (rss) |
| NDTV (×3 web + 1 broken RSS) | `ndtv.com` + dead FeedBurner | `feeds.feedburner.com/ndtvnews-top-stories` (1 RSS, 6 topics) |
| India Today | `indiatoday.in` (web) | `indiatoday.in/rss/home` (rss) |
| The Hindu (×5 web + 1 RSS) | `thehindu.com` (web) | Existing RSS linked to all 8 topics |
| ToI (1 web + 1 RSS) | `timesofindia.indiatimes.com` (web) | Existing RSS linked to all 4 topics |
| RTI Kerala (×3 dupes) | 3 identical records | 1 record (2 dupes deleted) |

**Evidence:**
- RSS feeds return 20 article-level URLs per cycle — each is a real article
- Web homepage scraping produced 5 articles + 1 homepage garbage per cycle
- RSS is 4x more articles with zero garbage

**Rationale:**
- RSS is strictly superior for news sites: more articles, direct article URLs, no homepage garbage, no depth-crawling needed
- Web scraping reserved for niche sites without RSS (idrw.org, Bellingcat, defence.pk)

**Revert risk:** Switching back to homepage web scraping would reduce article volume by 4x and reintroduce homepage garbage.

---

## Garbage Cleanup

**Action:** Deleted 2,803 homepage/category content_items + 150,284 extracted_entities + 178 near_duplicates
**Date:** 2026-05-26

Deleted URLs include: all homepage/category pages for Deccan Chronicle, The Hindu, NDTV, ToI, Eenadu, India Today, Manorama, Mathrubhumi.

---

## Clustering — Leiden Edge Threshold

**Parameter:** `clustering_similarity_threshold` in `services/analyst/anveshak/analyst/settings.py`
**Change:** 0.70 → **0.55**
**Date:** 2026-05-26

**Evidence:**
- Pipeline health showed 49–95% of items unassigned across topics after all quality fixes
- LAC topic: 21 items scraped, only 1 assigned to a cluster (95% unassigned)
- IOR topic: 61 items scraped, 47 unassigned (77%)
- Pakistan LoC: 36 items, 24 unassigned (67%)
- Broad topics accept articles with relevance scores as low as 0.117 — these articles cover diverse sub-narratives (shipping, pirates, Chinese navy, Indian deployments) with pairwise cosine similarities of 0.30–0.55, well below the 0.70 edge threshold

**Rationale:**
- 0.55 allows articles with moderate similarity to form edges in the Leiden graph — creates more clusters (each covering a broader narrative)
- For OSINT, not missing signals (recall) matters more than cluster purity (precision)
- The near-duplicate threshold (0.95) is unchanged — it still prevents paraphrased articles from inflating ISC
- Entity MinHash blending (30% weight) helps compensate — articles sharing entities cluster together even at lower cosine similarity

**Revert risk:** Setting back to 0.70 would return to 49–95% unassigned items. Most articles would never enter clusters, never contribute to ISC, and never trigger signals. The signal engine becomes blind to narratives reported by diverse but moderately-similar sources.

---

## Clustering — Incremental Assign Threshold

**Parameter:** `cluster_assign_threshold` in `services/analyst/anveshak/analyst/settings.py`
**Change:** 0.70 → **0.60**
**Date:** 2026-05-26

**Evidence:**
- Same root cause as the Leiden edge threshold — new articles couldn't reach the 0.70 threshold to join existing clusters
- Incremental assignment (new items → nearest existing centroid) uses this threshold independently from Leiden
- Per configuration-hygiene rule: separate thresholds for separate mechanisms

**Rationale:**
- 0.60 is slightly higher than the Leiden threshold (0.55) because assignment to an existing centroid should be stricter than forming a new edge — the centroid represents the cluster's average meaning, so matching it at 0.60 is roughly equivalent to matching individual cluster members at 0.55
- Set independently per the "one setting, one purpose" rule

**Revert risk:** Setting back to 0.70 would cause new items to fail incremental assignment and fall through to full Leiden re-clustering. This wastes compute and can create redundant small clusters instead of growing existing ones.

---

## ISC — Count Distinct Sources, Not Platforms

**Parameter:** `count_independent_sources()` in `services/analyst/anveshak/analyst/clustering.py`
**Change:** `len(set(platforms))` → `len(set(source_ids))`
**Date:** 2026-05-27

**Evidence:**
- After consolidating NDTV, Hindu, ToI from web to RSS sources, all topics had max 2 platforms (rss + web)
- ISC=2 was the ceiling — impossible to reach ISC=3 even with 10 different news organisations all confirming the same narrative
- Example: NDTV RSS + Defense News RSS + The Hindu RSS all in same cluster = ISC 1 (all "rss") — should be ISC 3

**Rationale:**
- ISC measures source independence for corroboration. Three different news organisations reporting the same narrative IS corroboration, regardless of whether they deliver via RSS, web, or Telegram
- The SQL query changed from `SELECT DISTINCT s.platform` to `SELECT DISTINCT ci.source_id`
- `EmbeddingRow` field renamed from `platform` to `source_id`
- `ClusterData` field renamed from `platforms` to `source_ids`

**Revert risk:** Reverting to platform-based ISC would collapse all RSS sources into ISC=1, making it impossible for RSS-heavy topics to fire signals at threshold ≥ 2. This is especially critical after the source consolidation that moved most news sites to RSS.

---

## Engine C — Identifier Intelligence (Initial Values)

**Date:** 2026-06-15

These are initial values set at Engine C launch. No tuning yet — baselines for future calibration.

| Parameter | Value | Location | Rationale |
|-----------|-------|----------|-----------|
| Identifier extraction confidence | 0.6–1.0 by type | `identifiers.py` | PHONE_IN 0.6 bare / 0.85 context / 0.95 prefix. UPI/GSTIN/crypto 1.0 (low FP). PAN 0.8 (context-required). BANK_ACCOUNT 0.7 (HIGH FP). |
| Template keyword weight | 0.6 | `templates.py:_KW_WEIGHT` | Keywords drive most matches. Identifiers are confirmation. |
| Template identifier weight | 0.4 | `templates.py:_ID_WEIGHT` | Lower than keywords — not all fraud content contains identifiers. |
| Template confidence threshold | 0.5 | `templates.py:_CONFIDENCE_THRESHOLD` | Below 0.5 → too many false matches on generic financial content. Above 0.6 → misses mule recruitment (fewer keywords). |
| Template match signal thresholds | CRITICAL=1, HIGH=2, MEDIUM=3 | `template_signals.py` | CRITICAL fires immediately (investment_fraud, mule_recruitment). HIGH needs corroboration. MEDIUM needs pattern. |
| Identifier cluster min_sources | 2 | `identifier_clustering.py:build_clusters` | 1 source = not yet convergence. 2+ sources = independent confirmation. |
| Identifier cluster min_items | 2 | `identifier_clustering.py:build_clusters` | Single mention could be noise. 2+ mentions from 2+ sources = signal. |
| `identifier_signal_threshold` | 2 (default) | `topics.identifier_signal_threshold` | Per-topic, analyst-configurable. SEBI may want 3 (fewer alerts), Police Cyber 2 (catch more). |
| `IDENTIFIER_CLUSTER_INTERVAL_S` | 300 | `settings.py` | Same cadence as narrative clustering. Could reduce to 60s for high-velocity topics. |

---

## Mobilization Lexicon - Vocabulary Version

**Parameter:** `version` in `infra/configs/lexicons/mobilization.yaml`
**Change:** 1 -> **2**
**Date:** 2026-09-11
**Issue:** #50

**Evidence:**
- Version 1 had no pattern for the construction that names a destination and tells people to go there, in either script.
That idiom names the largest mobilization event in the demonstration corpus, so the gap was visible on screen.
- The absence indicated the list had been assembled English-first, so the sweep looked for other assembly idioms in the same class.
- Fifteen patterns were added: five transliterated (`en_chalo`, `en_chalo_hashtag`, `en_kooch`, `en_human_chain`, `en_jail_bharo`)
and ten Devanagari (`hi_chalo`, `hi_kooch`, `hi_gherao`, `hi_hartal`, `hi_upasthit`, `hi_shamil`, `hi_morcha_nikalna`,
`hi_manav_shrinkhala`, `hi_jail_bharo`, `hi_dharne_par_baithenge`). The lexicon went from 18 patterns to 33.
- Measured with `uv run python -m benchmark.mobilization --arm lexicon`, which was added in the same change.
Both columns are the same 46-example synthetic harness set, which was extended in the same change,
so the version 1 column is that version re-measured on the extended set rather than a number recorded earlier:

| Metric | Version 1 | Version 2 |
|--------|-----------|-----------|
| Precision | 1.00 | 1.00 |
| Recall | 0.28 | 1.00 |
| Date and place accuracy | 0.60 | 0.78 |

- The 18 positives include the idioms the new patterns were written for, so the recall figure is 5/18 -> 18/18 by construction.
It says the patterns work, not that they generalise.
The precision figure is the one that carries information, because the 28 negatives are all false positives
found in two rounds of review of these patterns: `chalo` as ordinary speech, as a film title and in a Title Case headline,
`चलो` after a pronoun or a speech verb, the past-tense `निकाली` and `बनाई गई`, the court-summons `उपस्थित होने`,
the past-narrative `शामिल होने`, a withdrawn or postponed `हड़ताल का ऐलान`,
and a `जेल भरो` agitation reported decades after the fact.
All 28 are correctly rejected by version 2.

**Rationale:**
- Recall was the whole point, and precision is the number that had to hold. It did.
- Every added pattern is a call to assemble. None names an organisation, a viewpoint or a grievance,
which is the constraint the lexicon file states and two unit tests now assert against the compiled patterns.
- A noun that is also an ordinary word, or a party wing, carries a forward-looking verb rather than standing alone.
Bare verb stems are not listed, because `निकाल` prefix-matches `निकाली` and would fire on a procession already taken out.
- `en_chalo` is the one case-sensitive pattern in the file, which is a loader capability added with it.
Lower-case `chalo` is ordinary Hinglish speech, and folding case made every such sentence a signal.
Only the destination-first order is listed: the reverse order is the Bollywood title form more often than it is a call.
- The idiom still matches in reportage that quotes the slogan. That is intended: the slogan is the call,
and the signal cites the sentence it matched, so an analyst reads the context.

**Known limits, measured or reasoned, not hidden by the numbers above:**
- `en_chalo` is case-sensitive, so the lower-case and all-caps forms the slogan takes on social platforms are missed.
`en_chalo_hashtag` covers the hashtag, which is never ordinary speech and can therefore fold case.
A plain lower-case `dilli chalo` in running text is not detected, and that is the price of rejecting `he said chalo`.
- `en_chalo` also requires the slogan not to run straight into another capitalised word,
so a headline reading `Dilli Chalo March 18` is missed while `Dilli Chalo on March 18` is caught.
- The transliterated patterns are tagged `en`, and detection selects patterns by the item's language label.
Latin-script Hinglish that the detector labels `hi` never reaches them, which is where this slogan most often lives.
Nothing in this change can observe that gap: every test and every labelled row carries a hand-written language,
so the precision figure covers detection given a correct label, never the label itself.
Tracked as #56; fixing it means selecting patterns by script, which is signal-path work.

**Revert risk:** Returning to version 1 loses every call to assemble phrased in the destination idiom,
which on the demonstration corpus is the largest mobilization event in it.
The numbers above are measured on a synthetic harness set and say nothing about the confirmation model,
which stays disabled until a labelled set drawn from public reporting exists (#34).

---

## Mobilization Lexicon - Pattern Selection and Vocabulary Version

**Parameter:** `version` in `infra/configs/lexicons/mobilization.yaml`, and the selection rule in `find_calls_to_assemble`
**Change:** 2 -> **3**, and pattern selection moves from the item's `language` label to the script the text is written in
**Date:** 2026-09-12
**Issue:** #56, follow-up to #50

**Evidence:**
- Every transliterated pattern in the lexicon is tagged `en`, and selection was by the item's `language` label.
Latin-script Hinglish that the detector labelled `hi` therefore never reached `en_chalo`, `en_chalo_hashtag`, `en_kooch`,
`en_jail_bharo`, `en_dharna` or `en_bandh_call`, which is the content those patterns were written for.
- Nothing could observe the gap: every unit test and every labelled row carried a hand-written, correct `language`,
so the 1.00 precision recorded for version 2 described detection given a correct label and never the label itself.
- Ten rows whose `language` deliberately contradicts the script of their text were added to the labelled set,
in both directions and including one code-mixed item, taking it from 46 examples to 56.
Both columns below are that same 56-example set, so the version 2 column is that version re-measured on it:

| Metric | Version 2, selection by label | Version 3, selection by script |
|--------|-------------------------------|--------------------------------|
| Precision | 1.00 | 1.00 |
| Recall | 0.75 | 1.00 |
| Date and place accuracy | 0.78 | 0.83 |

- The six recall misses are the six mislabelled positives, which is the gap by construction.
Precision is the figure that carries information: the ten new rows include four mislabelled negatives,
and selecting by script must not buy recall by trying every pattern on every item. It did not.
- The vocabulary is unchanged. Not one pattern was added, removed or edited, and the version moved because
each entry gained a `script` field and because the evidence on a fired signal has to distinguish the two selection rules.

**Rationale:**
- The script a text is written in is observable in the text. The language label is a model's output about it,
and detection that depends on that output being right fails silently when it is wrong.
- Selection is still narrow: a Devanagari pattern is not tried on Latin text, so the precision the version 2 negatives
bought is intact. Code-mixed content tries both scripts, since one label is wrong for it whichever label it carries.
- Text in no recognised script still tries every pattern, which is the property #33 wrote for a mislabelled item.
- Place markers are selected by script for the same reason, or a mislabelled item would be read with the wrong marker set.
On code-mixed text the markers of the script the item is mostly written in are tried first,
since the English markers are the longer strings and a length-ordered sweep would let a Latin footer name the place of a Hindi call.
- Text in a script the file does not cover, Bengali or Tamil or an item of digits alone, falls back to every pattern and logs that it did.
The fallback tests the script set rather than the candidate list, or a single `script: any` entry in a customer's file
would be the whole candidate list for such an item and hide every other pattern from it.
- `language` stays on each entry and in the function signature. It documents which language a phrase belongs to,
and a disagreement between the label and what matched is logged at INFO rather than being invisible.

**Revert risk:** Returning to selection by label reinstates the gap above, measured here as recall 1.00 -> 0.75
on a set where a quarter of the positives carry a wrong label.
A real detector labels Latin-script Hinglish `hi` routinely, so the production loss is not bounded by that number.

---

## Embedding Model - multilingual-e5-small Evaluated, Not Adopted

**Parameter:** `embedding_model` (`EMBEDDING_MODEL`) in `services/analyst/anveshak/analyst/settings.py`.
**Change:** none. `all-MiniLM-L6-v2` stays; `intfloat/multilingual-e5-small` was measured and rejected.
**Date:** 2026-11-23

**Evidence:**
- Full-text golden set `tests/fixtures/relevance/india_pakistan_border_fulltext.jsonl`, 311 items, 40 relevant, labels frozen in `d633959` before any run. Full tables in `hardware.md`, "Embedding model gate".
- Relevance AP on full text: MiniLM 256 tokens 0.504, MiniLM 512 tokens 0.639, e5 0.656 to 0.683.
- Clustering best pairwise F1 on relevant items: MiniLM 0.754, e5 0.551 to 0.692.
- Hindi-English same-story AUC: MiniLM on NLLB translation 0.993, e5 on the Hindi original 0.994.
- e5-small peaks at 994 MiB RSS; the scheduler that serves `/internal/embed` is limited to 1 GiB.

**Rationale:** the gate criteria were pinned before the run. e5 showed no cross-language gain, because translation already gives MiniLM near-perfect story matching, and it clustered worse. The relevance gain is mostly from reading more of each item, which MiniLM at 512 tokens also gets.

**Revert risk:** adopting e5-small anyway means re-embedding all four vector columns and recalibrating every embedding threshold (its cosines sit near 0.8 to 0.9, not 0.3 to 0.7) for a model that measured worse at clustering.

---

## Topic Relevance - Go/No-Go Rule for Relevance Changes

**Parameter:** none; this is the decision rule every later relevance change is judged by, whether it changes the embedding model, sequence length, chunking, or how the topic query is built.
**Change:** no rule → the per-Topic rule below, with no setting changed.
**Date:** 2026-11-24, recorded before the baseline of issue #104 and before any candidate run, following ADR 0007 decision 8.

**Rule:** full text in `hardware.md`, "Relevance go/no-go rule".
- Relevance is average precision from `scripts/eval_relevance.py`, with a paired bootstrap at 95% confidence that resamples items.
- Clustering is best pairwise F1 from `scripts/eval_clustering.py`, averaged over five Leiden seeds, with a bootstrap at 95% confidence that resamples stories, each with all its items; an item with no `story_id` is a one-item story.
- A change counts as better only if the 95% interval of its AP gain lies wholly above zero on each labelled Topic separately.
- A change is rejected if its best pairwise F1 on any labelled Topic falls below the lower edge of the baseline's 95% interval for that Topic.
- Pooled AP, one AP over the items of all labelled Topics with each item scored against its own Topic, only breaks a tie between candidates that all pass, and never makes a failing change pass.
- When no candidate passes, the baseline stays.
- The clustering bootstrap arrives in issue #99 and pooled AP is not computed by any script yet; both must exist before the rule they serve is applied.

**Evidence:** the only full-text golden set has 40 relevant items in one Topic.
On a set that small, AP is estimated in issue #93 to move by about 0.1 from which items happened to be labelled, so the measured 0.639, 0.656 and 0.683 of the e5-small gate above are probably indistinguishable.
The paired bootstrap of issue #94 now gives every AP an interval, and the clustering eval gets the story bootstrap in issue #99.

**Rationale:** the rule is fixed before any baseline or candidate is measured, so the result cannot shape it.
Judging each Topic separately stops a gain on one Topic from hiding a loss on another, and stops the largest Topic from deciding the verdict, which a pooled score would allow.
The clustering floor uses the baseline's interval rather than a required gain, because a relevance change only has to leave clustering no worse than its noise.
Resampling stories rather than items for clustering keeps the items of one story together, as clustering sees them.

**Revert risk:** without a rule fixed in advance, a relevance change is kept or dropped on a difference that may be labelling noise, and the criteria can drift towards whichever result the run produced.

---

## Topic Relevance - Measured Baseline on Three Topics

**Parameter:** none; this is the baseline the go/no-go rule above compares every relevance change against.
**Change:** none. `all-MiniLM-L6-v2` at 256 tokens and the topic relevance cutoff of 0.35 stay.
**Date:** 2026-12-05, issue #104.

**Evidence:** full tables and conditions in `hardware.md`, "Relevance and clustering baseline on three Topics" and "Story recall Replay".
- Labels: border set last changed in `d2f9845` and declared frozen in `d633959`, Malik-visit set in `ba056e8`, cyber fraud set in `d89abba`.
- MiniLM on the NLLB translation, query of Topic name plus keywords, 256 against 512 tokens; bootstraps of 10,000 resamples, seed 0, 95% intervals; Leiden seeds 0 to 4; run in `analyse-worker` (4 CPUs, 6 GiB) on an Apple M3 Pro under Colima.
- AP at 256 tokens: border 0.504 (0.352 to 0.661), Malik visit 0.941 (0.852 to 0.997), cyber fraud 0.893 (0.810 to 0.951).
- AP gain at 512 tokens: border +0.134 (+0.038 to +0.222); Malik visit +0.013 (-0.008 to +0.046); cyber fraud +0.002 (-0.029 to +0.031).
- Clustering best pairwise F1 at 256 tokens: border 0.754 (0.635 to 1.000), Malik visit 0.866 (0.866 to 1.000, degenerate: two stories), cyber fraud 0.333 (0.024 to 0.857).
- F1 change at 512 tokens: border -0.106 (-0.194 to +0.030), Malik visit -0.144 (-0.144 to +0.000), cyber fraud +0.024 (-0.267 to +0.258).
- Story recall in a Replay at today's settings: border corpus 0.14 (4 of 28 multi-Source stories), must-pass `musadik-malik-sco-visit` passed; cyber fraud corpus 0.25 (1 of 4).

**Rationale:** the clustering drop from 256 to 512 tokens is not distinguishable from zero on any Topic, so the earlier single-number reading of it (0.754 against 0.647) was within noise.
Under the go/no-go rule, 512 tokens is not better: its AP gain lies above zero on the border Topic only (rule 1 fails), and on the Malik Topic its F1 falls below that Topic's floor (rule 2 fails there), a floor taken from a two-story bootstrap that cannot settle a clustering question.
The baseline stays at 256 tokens.
The Malik-visit must-pass story passed only through a cluster it shares with another story, with 4 of its 17 items over the 0.35 cutoff, so it is a fragile pass rather than a fixed failure.

**Revert risk:** none; nothing changed. A later change judged against a different baseline, or without these intervals, is judged on noise.

---

## Clustering - Baseline Re-recorded on the Live Entity Blend

**Parameter:** none; this re-records the clustering half of the baseline above on the system the analyst runs.
**Change:** none.
`ENTITY_BLEND_WEIGHT=0.3` and `CLUSTERING_SIMILARITY_THRESHOLD=0.55` stay.
**Date:** 2026-12-07, issue #107.

**Evidence:** full table and conditions in `hardware.md`, "Clustering baseline on the live entity blend".
- `scripts/eval_clustering.py` had clustered every item with no entity fingerprint, so the #104 clustering numbers are cosine-only clustering, which is not deployed.
  It now builds fingerprints with the analyst's own NER (`en_core_web_md` 3.8.0) and MinHash (128 permutations) and clusters on the live blend by default.
- With the blend weight at 0 it reproduces the #104 numbers exactly on all three Topics.
- MiniLM at 256 tokens on the NLLB translation, relevant items, thresholds 0.400 to 0.975 (live 0.550 included), Leiden seeds 0 to 4, paired bootstrap of 10,000 resamples over stories, seed 0, 95% intervals; labels and container as for the #104 baseline.
- Best pairwise F1 on the live blend: border 0.754 (0.635 to 1.000) at 0.475, Malik visit 0.866 (0.866 to 1.000) at 0.450, cyber fraud 0.533 (0.020 to 1.000) at 0.650.
- Blend minus cosine only: border +0.000 (-0.021 to +0.021), Malik visit +0.000 (+0.000 to +0.000), cyber fraud +0.200 (-0.050 to +0.457).
- F1 and recall at the live 0.55 on the blend: border 0.534 and 0.409, Malik visit 0.441 and 0.311, cyber fraud 0.265 and 0.900; on cosine only the border and Malik recall there is 0.881 and 0.801.

**Rationale:** rule 2 of the go/no-go rule needs a floor taken from the deployed system.
That floor barely moved: its lower edge stays 0.635 (border) and 0.866 (Malik visit), and moves from 0.024 to 0.020 (cyber fraud).
The #104 entry above stays as recorded; from this entry on, rule 2 reads its floor from the live blend.
The blend lowers every score, so its best threshold sits near 0.45 to 0.48 on the border and Malik Topics, well below the live 0.55, where it recovers under half the same-story pairs.
That is a calibration problem of the blend and threshold together, recorded here and left to a separate, measured change.

**Revert risk:** reading rule 2's floor from the cosine-only numbers would judge relevance changes against a clustering system the analyst does not run.

---

## Clustering - Threshold Lowered to 0.50 for the Border Pilot

**Parameter:** `clustering_similarity_threshold` in `services/analyst/anveshak/analyst/settings.py`, and its default in `infra/compose.yml`.
**Change:** 0.55 to 0.50.
`ENTITY_BLEND_WEIGHT=0.3` and `CLUSTER_ASSIGN_THRESHOLD=0.60` stay.
**Date:** 2026-12-09, issue #108.

**Evidence:** pairwise F1 (recall) from `scripts/eval_clustering.py` under the #107 baseline conditions, Leiden seeds 0 to 4, live blend:

| Topic | at 0.55 | at 0.50 | best |
|---|---|---|---|
| Border | 0.53 (0.41) | 0.74 (0.85) | 0.754 at 0.47 to 0.50 |
| Malik visit | 0.44 (0.31) | 0.72 (0.64) | 0.866 at 0.47 and below |
| Cyber fraud | 0.26 (0.90) | 0.17 (1.00) | 0.571 at 0.66 |

A check of an adaptive threshold, set per Topic from a percentile or z-score of its own pair similarities, carried over between Topics worse than a fixed one in a leave-one-Topic-out test, so no adaptive threshold was pursued.

**Rationale:** this is a pragmatic change for a pilot on the India Pakistan border Topic with a real analyst, not a pass of the #108 decision rule.
0.50 sits inside the border Topic's best range and is the higher, more precise end of it.
The Malik visit Topic gains too.
The cyber fraud Topic loses 0.09 F1, but its golden set holds 10 same-story pairs against 893 different-story pairs, so its F1 reads mostly how many false pairs get through.
Whether separate scams told in the same words are one narrative or several is an open product question, and it decides what the cyber fraud labels should be.
What the analyst misses in the pilot decides the next clustering change.
`tests/unit/test_clustering_settings.py` keeps `clustering_similarity_threshold <= cluster_assign_threshold` and the compose default equal to the settings default.

**Revert risk:** back at 0.55 the blend recovers 41% of same-story pairs on the border Topic.
Not yet confirmed in a Replay; story recall at 0.50 on `corpora/border_malik_stories.jsonl` is still to be measured.

---

## Parameters NOT YET Changed (candidates for future tuning)

| Parameter | Current | Candidate | Reason to consider |
|-----------|---------|-----------|-------------------|
| `BACKFILL_SIMILARITY_THRESHOLD` | 0.85 | 0.75 | Zero cross-topic matches found for 5 topics at 0.85 |
| `NEAR_DUPLICATE_SIMILARITY_THRESHOLD` | 0.95 | — | Working well, no change needed |
| `NAV_ICON_HIT_RATIO` in `sdk/anveshak/quality.py` (was `_NAV_ICON_HIT_RATIO` in scraper `clean.py`) | 0.40 | — | Working well, occasional false positives on Al Jazeera |
| `PAYWALL_THRESHOLD` in `sdk/anveshak/quality.py` (was `_PAYWALL_THRESHOLD` in scraper `clean.py`) | 3 indicators | — | Working well |
