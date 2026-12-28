---
name: Quality ratio waiver for substantial clean text
description: Clean text of 500 chars or more is exempt from the clean/raw ratio rule, and from that rule only; HTML-heavy sites produce low ratios on real articles
type: pattern
confidence: high
---

## Problem

The clean-to-raw ratio rule (`clean_text / raw_text < threshold`) falsely rejected real articles from HTML-heavy news sites.
Modern sites serve 20 to 90 KB of HTML for a 3 to 5 KB article, so a ratio of 0.06 to 0.12 is normal for legitimate content on sites like idrw.org, NDTV and Al Jazeera.

## Solution

Waive the ratio rule for clean text of 500 characters or more.
In `anveshak.quality.classify` (ADR 0011) the waiver is the last condition of rule 7:

```python
# Rule 7: only a scraped page has a raw text distinct from its clean text.
if (
    origin is ContentOrigin.SCRAPED_PAGE
    and raw
    and len(clean) < settings.content_ratio_waiver_min_chars    # the waiver
    and len(clean) / len(raw) < settings.content_min_clean_ratio
):
    return verdict("low_quality", "ratio")
```

Both numbers are settings, `CONTENT_RATIO_WAIVER_MIN_CHARS=500` and `CONTENT_MIN_CLEAN_RATIO=0.08`.

## Critical ordering constraint: the waiver waives one rule

Before ADR 0011 the waiver was written as an early `return "good"`, so it waived every rule after it, not only the ratio.
That was safe for the paywall and nav-icon rules, which ran before it, but the unique-word and punctuation rules lived in the analyst's separate classifier.
Folded into one classifier behind the early return, a long repeated navigation menu would have passed on length alone.

So the waiver is a condition of rule 7 and nothing else, and every other rule runs first:

```python
def test_long_repeated_menu_no_longer_passes_on_length():
    menu = "Home News Sports Business Technology Lifestyle Videos Photos " * 12
    assert verdict(menu, raw="x" * 20_000, origin=SCRAPED) == ("low_quality", "unique_ratio")
```

A length threshold that short-circuits a classifier is a hole for every rule added below it later.
Express a waiver as a condition of the rule it waives.

## Why 500 chars

500 chars is about 3 to 4 paragraphs.
Below 500, the ratio is a useful signal: very short text from a heavy page is likely a nav fragment.
Above 500, the text is substantial enough that the ratio says nothing.

## The length rule counts words, not characters

The waiver above is a character threshold on purpose: it is a statement about how much HTML a page served, which is a character-level fact.
The length rule is not.
It asks whether the text carries an article's worth of content, and that is measured in words, because Devanagari says in roughly half the characters what Latin script needs 100 for.
See `quality-gate-unicode-ranges.md` and `sdk/anveshak/text.py`.

## See also

- `docs/tuning_history.md`: the evidence behind the 0.15 to 0.08 ratio change
- `quality-gate-all-consumers.md`: every consumer must apply quality filters
- `persisted-verdict-nobody-downstream-reads.md`: why there is one classifier
