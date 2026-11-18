# Per-Topic Relevance Auto-Calibration

## Problem

A global relevance threshold (0.35) filtered out 74-96% of scraped content because
different topics have vastly different score distributions:

| Topic | Median Score | Surviving @0.35 |
|-------|-------------|-----------------|
| IOR Maritime | 0.142 | 6% |
| LAC Military | 0.255 | 4% |
| Pakistan LoC | 0.208 | 18% |
| Disinfo | 0.206 | 17% |

Broad topics (maritime security, geopolitics) produce lower similarity scores
against their keyword embedding than narrow topics (specific person or event).
A single threshold cannot work across topic breadths.

## First fix, and why it was wrong

The first calibration set each topic's cutoff to the 40th percentile of its last 7 days of scores, clamped to [0.08, 0.50].
That passes 60% of every topic, whatever the items are.
On a narrow topic fed by general news feeds the relevant items are a small high tail.
India Pakistan Border Tension had a median of 0.193 and only about ten on-topic items above 0.35, so the percentile cutoff came out near 0.17 and passed mostly junk.
Scores alone cannot tell a narrow topic on broad feeds from a good feed where most items are relevant.
A percentile is wrong for the first, and a pure outlier rule is wrong for the second.

## Fix: stand out from the topic's own background

`relevance.compute_calibrated_threshold`, run by the analyst-scheduler on startup and every 6 hours:

```
background = median(scores)                 # last 7 days, embedded, not low_quality
spread     = 1.4826 * MAD(scores)           # robust standard deviation
standout   = background + k * spread        # k = RELEVANCE_CALIBRATION_NOISE_K, default 3.0
cutoff     = max(floor, min(default, standout))
```

- The global default (`TOPIC_RELEVANCE_THRESHOLD`, 0.35) is the cap, so calibration only ever lowers the cutoff.
- Narrow topic on broad feeds: standout is above the default, so the default holds.
- Good feed: the background itself is high, so the default holds and the good items pass.
- Vague topic with all scores low: the cutoff drops to its standout, and only the tail passes.
- A topic with fewer than `RELEVANCE_CALIBRATION_MIN_ITEMS` items, or a zero spread, is skipped with a logged reason and keeps its stored cutoff.
- A change under 0.005 is not written, to avoid churn.

Before changing how relevance is scored, measure it with `scripts/eval_relevance.py` over `tests/fixtures/relevance/`.
The baseline is in `hardware.md`.

## Quality Gate Enforcement

When adding a per-topic threshold, verify it's used at EVERY consumption point:
1. Clustering SQL — uses `resolve_threshold(per_topic)` ✅
2. Content feed API — reads from topics table ✅
3. Reporter RAG chunks — was MISSING, had to add ✅
4. Pipeline health script — was hardcoded 0.35, had to fix ✅
