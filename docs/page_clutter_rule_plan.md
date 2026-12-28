# Page clutter rule

A quality rule that recognises a whole page stored as text, and an extraction chain that uses it to reject an extractor's output.
Depends on [the single quality classifier](single_quality_classifier_plan.md): the rule is added to `classify()` in `sdk/anveshak/quality.py`, and does not exist before that lands.

Each session: read this file, state the step, run TDD on it.

## Problem

Until `d4f6859`, the scraper stored Crawl4AI's `raw_markdown`: menus, share buttons and footers around the story.
Embeddings encoded site layout, clusters formed per outlet, and signals never fired.
See `.agents/skills/learned/references/whole-page-markdown-clusters-by-outlet.md`.

trafilatura now extracts the story, so the cause is fixed for today's outlets.
Nothing detects the same failure when it comes back.
Every current quality rule passed those pages: the 500-character waiver accepts any long text, and no rule asks whether the text is prose.
It comes back whenever trafilatura misreads a new layout, whenever the chain falls back to pruned markdown, and whenever a new outlet is added.

## Measurement

Measured on 2026-11-16, before the 609 legacy rows were deleted, from the backup in `../anveshak-backups/2026-11-16-clutter/`.
The clutter set is 549 rows stored before `d4f6859` with more than 8,000 characters of raw text.
The good set is the 501 rows stored or re-extracted afterwards.
Outlets: India Express, BBC Hindi, The Hindu, NDTV.

A line is short when it has 4 words or fewer, with words counted the same way as the length rule.

| Feature | Good p50 | Good p99 | Good max | Clutter p05 | Clutter p50 |
|---|---|---|---|---|---|
| share of lines that are short | 0.00 | 0.20 | 0.50 | 0.37 | 0.62 |
| line count | 9 | 125 | 176 | 45 | 173 |
| share of characters in lines ending a sentence | 0.97 | 1.00 | 1.00 | 0.38 | 0.56 |
| share of lines that are markdown bullets or headings | 0.00 | 0.44 | 0.57 | 0.20 | 0.28 |

The short-line share separates the two sets best.
At 20 or more lines and a short-line share of 0.30 or more:

- 539 of 549 clutter rows caught
- 1 of 501 good rows rejected

Of the 10 clutter rows missed, the 9 inspected were BBC Hindi pages that are in fact articles: a byline block, then prose.
They sat in the clutter set because they became duplicates during re-extraction, not because their text was clutter.
Recall on real clutter is close to complete.

The one good row rejected is an India Express article listing the twelve halts of a train route, one station per line.
Prose share does not rescue it: adding a prose-share condition at any threshold from 0.7 to 0.9 kept it and lost clutter.
This is the rule's known weakness: a real article built mostly from a short list.

The sample is four outlets and two days.
The thresholds are a starting point to recalibrate in step 1, not a result.

## Design

### The rule

`page_clutter`, in `classify()`, origin `SCRAPED_PAGE` only, after `nav_icon` and before `unique_ratio`:

```text
lines = non-empty lines of clean_text
short = lines with at most CONTENT_CLUTTER_SHORT_LINE_WORDS words
reject when len(lines) >= CONTENT_CLUTTER_MIN_LINES
        and len(short) / len(lines) >= CONTENT_CLUTTER_MAX_SHORT_LINE_SHARE
```

Starting values: 20 lines, 4 words, 0.30.
All three are settings in `QualitySettings`, so they enter `quality_ruleset` and a change reclassifies stored rows.

The rule is not applied to social posts.
A Telegram post with a line of emoji and a line of hashtags is short-lined by nature, and was never a whole page.

Words are counted by `anveshak.text.extract_words`, not `str.split()`.
A CJK or Thai line has no spaces, and `split()` would call every such line one word long and every such article clutter.

### The extraction chain uses the rule

`_extract_from_result()` in `services/scraper/anveshak/scraper/fetch.py` accepts an extractor's output today when it is at least `_MIN_ARTICLE_CHARS` long.
It also has to pass `classify()` without `page_clutter`.
A trafilatura output that fails falls through to pruned markdown, then to the httpx path, and for RSS to the feed body.

This turns a false positive from a lost story into a shorter one.
The train-route article would be stored as its feed summary rather than hidden.
Every rejection is logged at INFO with the extractor and the measured share, and counted on `scraper_extractor_used_total` as a fallback.

### Not in this plan: repeated lines per source

Lines repeated across many items from one outlet are the strongest evidence of chrome, and `scripts/pipeline_health.py` already measures them.
They are not a per-item rule: the evidence is the outlet's other pages, so it needs state, and a new outlet has none.
If step 1 shows the per-item rule is not enough, the next step is to strip such lines during cleaning, not to add a verdict.
That would also rescue the train-route article, since station names do not repeat across a source's items.

## Steps

1. **Grow the calibration set.**
   Save `raw_markdown` and trafilatura output for at least two pages from each source in the seed data, using the existing fixtures in `tests/fixtures/article_extraction/` as the pattern.
   Include list-heavy articles (schedules, results, live blogs) and pages in Devanagari, Arabic and one CJK language.
   Write `scripts/calibrate_quality_rules.py` to report each feature's distribution on the two sets and the caught and rejected counts at a threshold grid.
   Choose thresholds that reject no good fixture beyond list-heavy pages, and record the chosen values and counts in `docs/tuning_history.md`.
2. **Add the rule to `classify()`** test-first.
   Unit tests: the saved clutter fixtures fail with `page_clutter`; their trafilatura outputs pass; a CJK article passes; a social post shaped like clutter passes, because the rule is scraped-page-only; a text under the line floor passes whatever its shape.
   Add an invariant test that the starting thresholds catch every clutter fixture, so a tuning change that defeats the rule fails.
3. **Use the rule in the extraction chain.**
   Unit tests in `tests/unit/test_crawler_extraction_order.py`: trafilatura output judged clutter falls through to pruned markdown, both judged clutter fall through to httpx, and each fallback logs its reason.
   Extend `tests/integration/test_real_page_cluster.py`: with clutter text injected as the extractor's output, the item is stored from the next extractor, and the three-outlet story still forms one cluster and fires a signal.
4. **Reclassify live rows.**
   Run `scripts/reclassify_quality.py --dry-run` and inspect every row that would become `page_clutter`.
   Then run it for real.
5. **Watch it.**
   Add the `page_clutter` gate share per source to `scripts/pipeline_health.py`, next to the repeated-line check, with a warning when one source's share passes 10 percent.
   A spike means an outlet changed its layout and trafilatura stopped reading it.
6. **Docs.**
   Update the learned note `whole-page-markdown-clusters-by-outlet.md`: the detection is now a rule, not only a health check.

Exit: clutter fixtures rejected at insert and at extraction; a clutter page that reaches the chain is stored from the next extractor; live dry-run reviewed; `make test-ci` green.

## Risk register

| Risk | Mitigation |
|---|---|
| A list-heavy article is judged clutter | the extraction chain falls back to a shorter text instead of hiding the item; step 1 includes list-heavy fixtures; per-source repeated-line stripping is the next step if needed |
| CJK or Thai text judged clutter | words counted by `extract_words`; CJK fixture in steps 1 and 2 |
| Thresholds fit four outlets and two days | step 1 grows the set to every seeded source; thresholds are settings recorded in `quality_ruleset` |
| A layout change makes an outlet's every page clutter, and the outlet goes quiet | pipeline health warns per source on the gate share |
| The rule is tuned in `.env` until it no longer fires | invariant test against the clutter fixtures |
