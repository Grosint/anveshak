# RSS Fetch Paywall Validation

## When: enriching RSS entries with full-page fetches from paywalled news sites

## Problem

RSS feeds provide short summaries + article URLs. When the summary is too short
(`< rss_feed_full_text_min_chars`), the scraper fetches the full article via Crawl4AI.
See also `feed-summary-over-minimum-is-not-the-article.md`.
But metered-paywall sites (thehindu.com, etc.) return login/subscription wall HTML
instead of the article. The paywall text is long enough to pass the length check,
so it **replaces** the original RSS summary — making things worse, not better.

## Pattern

**Validate fetched content before accepting it as enrichment.**
Every writer of a fetched page body calls one gate, `body_gate.judge_page_body`
(`services/scraper/anveshak/scraper/body_gate.py`); the RSS poll calls it through
`rss.judge_fetched_body`, which adds that the page must beat the feed body.

```python
body, reason = judge_page_body(article, url, min_chars=settings.rss_full_text_min_chars)
if body is None:
    # reason is fetch_failed, too_short or paywall: keep the feed summary
    ...
```

A refused paywall logs `scraper.paywall_detected` with a `marker`: `text` for
wording in the extracted text, or the CSS class for a wall the document declares.

**`is_paywall_page()` uses indicator counting, not pattern matching:**
- Define a list of paywall-specific phrases ("you are logged in", "active subscription",
  "subscribers only", "sign in to read", etc.)
- Require 3+ distinct indicators to flag — avoids false positives on articles
  that mention subscriptions
- Runs on raw text before cleaning — catches the full paywall signal

## Why not just mark as low_quality?

Low-quality marking is a safety net, but the RSS summary (even if short) is more
useful than a paywall page. The correct fix is to **not replace good data with junk**,
then mark as low_quality as a secondary defense.

## Key insight

Length checks alone are insufficient for content enrichment. A paywall page can be
500+ chars of login form text. Always validate content semantics, not just length,
before accepting a replacement for existing data.

## A teaser carries no paywall wording

The Hindu serves a premium article to everyone as its first two paragraphs,
and walls a free one the same way once a browser session has read two. The
teaser is the article's own text, longer than the feed summary, with no paywall
phrase in it, so `is_paywall_page` passes it. Only the markup says so:
`<body class="art articlepaywall">`.

- Read the class from the `<body>` start tag (`walls.document_wall`), never as a
  substring: the same class is named in a style sheet on every Hindu page.
- `'articleType' : 'premium'` in the data layer is on free articles too, and
  `isAccessibleForFree` is False on free ones, so neither marks a wall.
- Fetch each article in a browser of its own (`fetch_article`). A shared browser
  carries the meter's cookies, and walled every article after the second.
