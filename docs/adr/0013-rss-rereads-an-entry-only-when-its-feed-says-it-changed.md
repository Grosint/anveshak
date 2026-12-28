# ADR 0013: RSS re-reads an entry only when its feed says it changed

- Status: Accepted
- Date: 2026-11-17
- Narrows: rule 3 (content dedup) for feed entries

## Context

A feed entry whose body or date the feed lacks needs a page fetch, and that fetch can open a browser.
Every poll fetched every such entry again, then dropped the row at insert on `content_hash` because nothing had changed.
A feed that runs past `scraper_job_timeout_s` therefore stopped at about the same entry on every run, and its tail might never be stored.
A second run over the same two feeds resolved 40 entries and stored 2.

Rule 3 says an edit must produce a new item.
Re-reading every page on every poll is the only way to see an edit the outlet does not announce.
That costs the whole poll budget on pages that almost never change.

## Decision

A poll skips the page fetch for an entry, and does not yield it, only when all of these hold:

1. Resolving it would fetch the page: its feed body is shorter than `rss_feed_full_text_min_chars`, or the feed gives no date.
   An entry the feed carries in full costs no fetch, and an edit to its feed body already changes `content_hash`.
2. Its URL is not a possible live page, since only the page lists its posts.
3. The same feed already gave the topic a row for the URL with a body of at least `rss_full_text_min_chars`, and the quality gate did not rate that row `low_quality`.
   A row stored from the feed summary alone is read again for the full article.
   A stored consent or interstitial page rated `low_quality` does not block the article.
4. The entry's latest feed time, the later of `published` and `updated`, is absent or not after the newest `created_at` for the URL among those rows.

The lookup is one query per feed, `SQL_STORED_RSS_ENTRIES`, scoped by `topic_id` and `source_id`.
Feed links are untrusted, so without the source scope any feed in the topic could list another outlet's URL with a long body of its own, and stop the real page from ever being read.
It compares the feed's time with our own `created_at`, so it needs no new column and works for rows stored before this change.
It is fail-open: a failed lookup is logged as `rss.stored_lookup_failed` and every entry is read, as before.
`RSS_SKIP_UNCHANGED_ENTRIES=false` turns the skip off and is the rollback.
Migration 006 indexes `content_items(topic_id, md5(url))` for the lookup.
The hash, not the column: a URL is scraped input with no length cap, and a btree entry holds about 2.7 kB, so indexing `url` itself would make a long-URL insert fail on every writer.

## Consequences

An outlet that bumps `updated` when it edits an article gets the article read again, and a changed text is stored as a new item, as rule 3 requires.
An outlet that edits an article without touching the feed's date is not read again.
That edit is lost, and this is the reading of rule 3 accepted for feed entries.
A re-read after a set age, to catch such silent edits, was considered and not taken up.
A feed that rewrites `updated` on every build never skips, which is the behaviour before this change.

Three cases keep reading an entry on every poll, as before this change, because no new row moves `created_at` forward:

- The feed bumps an entry's date but the page text is unchanged, so the insert conflicts on `content_hash`.
- Another topic stored the same text first; `content_hash` is unique across topics, so this topic holds no row.
- Another feed in the topic stored the same text first, and the source scope does not count its row.

Each fails toward reading, so nothing is lost but the saving.
None occurred on the live data when this was written: no RSS source belonged to two topics, and no URL was stored under two sources.
Recording when each entry was last read, even on a conflict, would close all three, and is the step to take if they become common.
Scripts and the Backfill call `fetch_rss_items`, which passes no lookup, so they still read every entry.

## Note, 2026-11-17: how a full body is decided

Condition 3 first read "a body of at least `rss_full_text_min_chars`".
That bar, 200 characters, also decided whether a feed body was the whole article.
Outlets put teasers of 200 to 260 characters in their feeds, so those teasers were stored as articles, never fetched, and then counted as full bodies by this skip.
On the first poll after a reset, 13 of 97 items held only the teaser.

Each item now records in its labels where its body came from, `body_source` set to `page` or `feed`.
A feed body is taken as the article only from `rss_feed_full_text_min_chars` (1000) up, and a fetched body is used only when it is also longer than the feed body.
`has_full_body` is true for a row the quality gate did not rate `low_quality` that meets one of these:

- `body_source` is `page`.
- The body is at least `rss_feed_full_text_min_chars` long.
- `body_source` is absent and the body is at least `rss_full_text_min_chars` long.
  This keeps the earlier behaviour for rows stored before the change.

A stored teaser is therefore read again on each poll until the page gives its body.
A short real article fetched from its page, such as 880 characters, is not.
A teaser stored before the change has no `body_source` and passes the legacy branch, so it is not read again.
A deployment holding such rows re-collects them to be rid of them.
`scripts/reextract_content.py` writes `body_source` as `page` on every row it replaces from a fetched page.
See `.agents/skills/learned/references/feed-summary-over-minimum-is-not-the-article.md`.
