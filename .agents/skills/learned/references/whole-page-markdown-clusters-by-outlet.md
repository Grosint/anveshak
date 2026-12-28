# Storing the Whole Page as Text Makes Clusters Form per Outlet

## Problem

Signals never fired.
In the live database, 39 of 40 clusters held one outlet, so `independent_source_count` stayed at 1 and never reached the threshold of 3.
Every test was green.

The scraper stored Crawl4AI's `raw_markdown`, which is the whole rendered page as text.
Menus, share buttons, app banners and footers filled the 256-token window of `all-MiniLM-L6-v2`.
Embeddings then encoded the site layout, not the story.
Two stories from one outlet looked more alike than one story from three outlets.

The same text broke a second check.
The Hindu's account menu ("You are logged in", "active subscription") sat in the markdown of every page, so `is_paywall_page()` refused the real article and only the 173-character RSS summary was stored.
Titles came from the first line of the body, so every India Express item was titled `_Sections_`.

## Rule

Crawl4AI fetches; trafilatura extracts.
`extract_article()` in `services/scraper/anveshak/scraper/fetch.py` reads the story out of the HTML the browser already rendered, with no second request.
Crawl4AI's pruned `fit_markdown` is the fallback for pages trafilatura cannot read as an article.
`raw_markdown` is never stored.

Take the title from the page metadata, not the first line of the body.

## Detection

Look at the live data, not the tests.
`scripts/pipeline_health.py` reports per article source the average `clean_text` length, the share of repeated titles, and the share of each item's opening made of lines repeated across the source.
It also warns when a topic has clusters but none with two or more independent sources.

`tests/integration/test_real_page_cluster.py` embeds saved pages from three outlets with the real model and asserts one cluster and one signal.
With page text in place of the extracted story, it fails.

## Anti-pattern

Judging extraction by whether text came back.
A page full of navigation is long, passes the quality gate, and is wrong.
