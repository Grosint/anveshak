# Feed summary over a minimum is not the article

## When: deciding whether a feed body is the whole article or a teaser to fetch past

## Problem

The RSS adapter took any feed body of at least `rss_full_text_min_chars` (200) as the whole article, and fetched the page only below it.
Outlets put 200 to 260 characters of teaser in `<description>`, which clears 200.
After a fresh reset on 2026-11-17, 13 of 97 stored items held only a teaser of 200 to 258 characters.
Fetching three of those URLs by hand returned 880, 3928 and 8334 characters, so the fetcher worked; it was never asked.
Every item passed the quality gate and no job failed, so nothing looked wrong except the corpus.

The same setting had three meanings:

1. Is the feed body the whole article?
2. Is a fetched page body usable?
3. Does a stored row hold a full body, for the ADR 0013 skip?

A value right for the second is wrong for the first, and length alone cannot answer the third.

## Pattern

- Two settings: `rss_feed_full_text_min_chars` (1000) decides whether a feed body is the article, and `rss_full_text_min_chars` (200) decides whether a fetched page body is usable.
  An invariant test asserts the first is above the second.
- A fetched body must also be longer than the feed body, or the item keeps the feed body.
- Every item records `body_source` (`page` or `feed`) in its labels.
  The skip reads it, because an 880-character article fetched from its page and a 250-character teaser differ only in where they came from.
- Every fallback is logged as `rss.body_feed_fallback` with a reason, and `rss.items_fetched` counts them per feed.

## Anti-pattern

A single length bar standing for "long enough to be the article".
A summary is written to be short and complete-looking, and its length says nothing about how long the article is.
Check the stored output per stage on live data: the tests passed throughout.
