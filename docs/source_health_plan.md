# Source health plan

Every active source shows `health_status = 'unverified'` and `last_checked_at = NULL`, even after 90 minutes of successful scraping.
This plan makes scrape results update source health, keeps a probe as the fallback, and puts the transition rules in one place.

## Observed on the live stack (2026-11-21)

- 7 active sources: 4 `rss` (created 2026-11-14), 3 `web` (created 2026-11-21 11:03).
- All 7 are `unverified`, and none has a `last_checked_at`.
- All 4 rss sources stored content items in the previous 90 minutes, so scraping works.
- The scrape-web-worker log has no `health.daily_check_done` line.

## Root cause

Only three paths write health:

1. `create_source` in `services/api/anveshak/api/routes/sources.py`.
   It runs only for sources created through the API.
   Sources inserted by `scripts/seed_watch_space.py` or by the social discovered-source insert (`services/social/anveshak/social/ingest.py`) never get a health write.
2. `POST /sources/{id}/check-health`, which an analyst triggers by hand.
3. The `check_all_source_health` cron in `services/scraper/anveshak/scraper/jobs.py`.
   It runs once a day at 02:00 UTC, and only for `rss`, `web` and `darkweb`.

`scrape_topic`, `poll_rss_sources` and `scrape_darkweb_topic` never record health.
A source that scrapes successfully every cycle therefore stays `unverified` for up to 24 hours.
A social source (telegram, x, reddit, youtube, bluesky) stays `unverified` forever.

Two more defects exist in the same area:

- The healthy, degraded and down transition rules exist in three copies: `health.py:_next_status`, the API `check_source_health` route, and the inline logic in `create_source`.
- Every copy reads `consecutive_failures` in Python, increments it and writes it back.
  A scrape and a probe that run at the same time can lose a failure.

## Decision

Scrape outcomes write source health directly.
The probe stays as the fallback for sources that no scrape reaches, mainly sources that are `down` and therefore excluded from scraping.
The rejected alternative was for a scrape to trigger the existing probe.
That doubles the requests to every source and reports what a second fetch saw, not what the scrape saw.

Health then means "the result of the latest contact with the source", whether that contact was a scrape or a probe.

## Phases

### Phase 0: reproduce in a test

1. Add an integration test against `anveshak_test`.
   Seed an rss source with no health row, run `poll_rss_sources` against a feed served by `httpx.MockTransport`, and assert `health_status = 'healthy'` and `last_checked_at IS NOT NULL`.
   It must fail on the current code.
2. Add a second test: a feed that raises on 3 consecutive cycles ends as `down` with `consecutive_failures = 3`.

### Phase 1: one shared health module

1. Pin the current transition rules with characterization unit tests before moving them:
   - healthy resets failures to 0;
   - a soft failure gives `degraded` and keeps the failure count;
   - a hard failure increments the count, and 3 or more gives `down`.
2. Create `sdk/anveshak/source_health.py` with:
   - `HealthOutcome`, a frozen dataclass of `status`, `error`, `hard_failure`;
   - `record_outcome(conn, source_id, outcome)`, which writes one row.
3. Compute the new failure count and status inside one `UPDATE`, using `consecutive_failures = consecutive_failures + 1` and a `CASE` for the status, so concurrent writers cannot lose a failure.
   Return the previous and new status, so callers can still count circuit-breaker trips and recoveries.
4. Move `services/scraper/anveshak/scraper/health.py`, the API `check_source_health` route and `create_source` onto it.
   Delete `_next_status` and the inline copies.
5. Rule threshold: the `down` threshold of 3 becomes a setting, with its compose env var, instead of a literal in three places.

### Phase 2: record health from scrapes

1. `poll_rss_sources._process_feed`:
   - the feed is fetched and parsed, even with 0 new entries: healthy;
   - the feed stream raises: hard failure, with the exception text as `health_error`.
2. `scrape_topic`, per source:
   - the page fetch fails or returns no content: hard failure;
   - the body gate refuses the page (paywall heuristic, short content): soft failure;
   - otherwise: healthy.
3. `scrape_darkweb_topic` follows the same rules as `scrape_topic`.
4. Write once per source per job, never once per item.
5. Social adapters: record one outcome per source in the social ingest path.
   Read that code first.
   The Redis circuit breakers there are per adapter, not per source, and must stay separate from source health.
6. A health write that fails is logged at WARNING and does not fail the scrape, because health is enrichment and the content is already stored.

### Phase 3: recovery and the probe

Risk: scrape queries exclude `health_status = 'down'`.
Once scrapes write health, 3 failed cycles mark a source down, and only the probe can bring it back.
With a daily probe, a short outage hides a source for up to 24 hours.

1. Add a cron that probes only `down` sources, on an interval from a setting (default hourly), with its compose env var.
2. Narrow the daily probe to active sources whose `last_checked_at` is NULL or older than 24 hours.
3. For a platform the probe cannot reach, log at INFO with the reason, rather than leaving the source `unverified` with no explanation.
4. Add an invariant test: the recovery interval is shorter than the daily probe interval.

### Phase 4: verify on real data

1. Rebuild the scrape workers and wait one scrape cycle.
2. Query `sources` on the live DB.
   The 4 rss sources must be `healthy` with a recent `last_checked_at`.
3. Check Source Manager in Playwright, logged in as the demo analyst: the health badge, the "Checked N ago" text, and the down count in the sidebar.
4. Run `make test-unit`, `make test-integration` and `make test-contract`.
5. Reviews: code-reviewer for the service code, security-auditor for the SDK and service writes.

## Test matrix

| Case | Layer | Expected |
|------|-------|----------|
| rss feed parses, 0 new entries | integration | healthy, failures 0, `last_checked_at` set |
| rss feed raises 3 cycles | integration | down, failures 3 |
| web page refused by paywall heuristic | unit | degraded, failure count unchanged |
| down source recovers on probe | integration | healthy, recovery counter incremented |
| scrape and probe write at the same time | integration | no failure lost |
| health write raises | unit | scrape still returns its inserted count |
| social source scraped | integration | health set for that source |

## Exit criteria

- No active rss, web or darkweb source that a scrape or probe has reached is `unverified`.
- A social source is `unverified` only until it yields its first item.
- One copy of the transition rules remains, in `sdk/anveshak/source_health.py`.
- A source marked `down` by a short outage returns within one recovery interval.

## Decisions made during implementation

- The daily probe reaches sources not contacted for 20 hours, not 24.
  The probe writes seconds after 02:00, so at 24 hours a source it reached yesterday is not yet stale at the next run, and would be probed every other day.
- A hard failure within `SOURCE_HEALTH_FAILURE_WINDOW_S` (600) of the last contact is not counted again.
  Sources are global and linked to several topics, so one outage in one poll cycle would otherwise count once per topic and take a source down in a single cycle.
- A social source that yields no items keeps the health it had.
  Adapters skip a channel they cannot read rather than raise, and a quiet channel cannot be told from a broken one.
- An adapter failure (auth, rate limit) is the adapter's circuit breaker's business and never touches a source's health.
- `POST /sources/{id}/check-health` records a failure without counting it, so an analyst's re-checks can never take a shared source down.
  For a platform the API cannot probe (darkweb, social) it returns 422 with the reason and writes nothing.
- With `SCRAPER_FOLLOW_LINKS` on, a web source is a section page, and both the scrape and the probe judge it by `health.source_page_outcome`: reachable and linking articles.
- A failure storing a page that was read is ours, not the source's, and records the source healthy.
- `health_error` is cleaned before it is stored: credentials and query strings are removed from URLs, and a feed parser's message, which quotes the feed, is replaced by the exception class.
- An RSS feed that parses but holds no entries is a hard failure in the scrape, as it already was in the probe.
  Phase 2 said "fetched and parsed, even with 0 new entries: healthy"; that still holds for a feed whose entries are all already stored.
  A feed with no entries at all is a dead feed, and one rule for both contacts beats two.
- A hard failure the API's re-check does not count still leaves a down source down.
  Not counting a failure must not read as a recovery.
- The API's on-demand web probe has no browser, so it judges the raw page rather than following `SCRAPER_FOLLOW_LINKS`.
  It can disagree with the scheduled probe, but since it can never take a source down, the scheduled contact decides.
- The test-matrix row "scrape and probe write at the same time: no failure lost" holds with the failure window off.
  With the window on, a scrape and a probe failing together are one failure by design; the integration tests pin both.
