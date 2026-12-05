# YouTube, Instagram and Facebook collection at scale

Anveshak must collect from YouTube, Instagram and Facebook for thousands of Sources without losing accounts, IP addresses or data quietly.
This plan replaces three separate scrapers with one shared collection layer and a fixed order of access methods.
It supersedes the library choice in `docs/facebook_scraper.md`.

## Current state (2026-12-05)

| | YouTube | Instagram | Facebook |
|---|---|---|---|
| Code | `services/social/anveshak/social/adapters/youtube_adapter.py` | `services/social/anveshak/social/adapters/instagram.py` | none, plan only in `docs/facebook_scraper.md` |
| Enabled | no, `YOUTUBE_ADAPTER_ENABLED=false`, no API key | no, `INSTAGRAM_ADAPTER_ENABLED=false`, no account | not applicable |
| Access | Data API v3, plus `youtube-transcript-api` and `yt-dlp` | `instagrapi`, the private mobile API, logged in | `facebook-scraper` planned |
| Keyword search | no | yes, as hashtags | no |
| Tested against the live platform | no | no | no |

Known defects in the existing code:

1. `yt-dlp` is not installed in the vision worker image.
   Every "Analyse Video" click fails with `yt-dlp not installed`.
   Checked on the running container: `ModuleNotFoundError: No module named 'yt_dlp'`.
2. `YouTubeAdapter._fetch_caption` calls `ytt_api.fetch(video_id)`, which requests English only.
   A Hindi-only video gets no transcript.
3. `_fetch_caption` labels every transcript `"auto"`, although its docstring says manual captions come first.
4. `youtube_max_video_size_mb` in the social settings has no caller.
   The vision job reads `vision_max_video_size_mb`.
5. `InstagramAdapter.authenticate` reads `instagram_session_path` but never calls `dump_settings()`.
   No session is ever saved, so every authentication is a full password login.
6. `INSTAGRAM_SESSION_PATH` is missing from `infra/compose.yml` and `.env.example`.
7. `InstagramAdapter` has no handler for a login challenge (checkpoint or two-factor).
8. `InstagramAdapter._extract_media_urls` reads only `thumbnail_url` and `video_url`.
   The images inside a carousel post (`resources`) are lost.

The `facebook-scraper` library in the Facebook plan targets `mbasic.facebook.com`.
Users of the library report that this site no longer works, and the library has had no regular maintenance since 2023.
This must be checked live before any Facebook code is written.

## What other agencies and vendors do

No agency has a clean, durable method for Meta platforms.
Public reporting shows four methods.

1. **Legal compulsion of the platform.**
   US agencies get data directly from Google, Meta and others through warrants, FISA Section 702 orders and National Security Letters.
   The platform hands over the data, including private messages.
   This is the largest method, and it involves no scraping.
   It works for named targets, not for broad monitoring.
2. **Fake account farms run by vendors.**
   Meta alleged that Voyager Labs used more than 38,000 fake accounts to scrape more than 600,000 Facebook profiles, and sued it in January 2023.
   Meta disabled more than 60,000 related accounts and pages.
   The case settled in December 2024 with a permanent injunction and a payment to Meta.
   In December 2021 Meta removed about 200 fake accounts tied to Cobwebs and about 100 tied to Cognyte.
3. **Large proxy networks.**
   Bright Data runs one of the largest residential proxy networks.
   Meta sued it and lost in 2024 on logged-out scraping of public data.
4. **In-house platform clients.**
   This is an inference, not confirmed in public reporting.
   Serious vendors probably write and maintain their own clients for the platforms' mobile APIs instead of depending on open-source libraries, and update them within days of an app change.

Lessons for Anveshak:

- Methods 2 and 3 are rungs 3 and 2 of the access ladder below.
  The architecture is the same; what differs is scale.
- The capability is mostly organisation: an account operations team, a reverse engineering team and budget.
  Scale targets for Instagram and Facebook therefore come from staffing, not from code.
- Method 1 is available to Indian agencies through Sahyog, BNSS Section 94 notices and IT Act Section 69 orders.
  Anveshak can find the accounts and prepare the request; the platform returns more than any scraper can reach.
- The platform sues the vendor, not the agency.
  Garud carries the legal risk of rung 3, so legal review comes before rung 3 goes live.
- Buying collection from a foreign vendor shows that vendor which Indian accounts are monitored.
  This breaks rule 10 and is rejected.

## Decision

### The access ladder

Each platform uses the most durable access method that works for the data needed, in this order:

1. **Official API.**
   It has a documented contract and rarely breaks.
2. **Logged-out reading of public pages.**
   No account exists to ban, and a logged-out reader does not accept the platform's terms.
   It breaks when the platform changes its pages.
3. **Logged-in reading with a burner account.**
   Only for data that rungs 1 and 2 cannot reach.
   It breaks often, and it costs accounts.

An adapter records which rung produced each item, so an analyst and an auditor can see how the item was obtained.

The order also reflects legal exposure.
In Meta v. Bright Data (US, 2024) the court found that logged-out scraping of public data did not breach Meta's terms.
That is a US ruling, not Indian law, and legal review must confirm the position for each deployment.

### Rules

1. **Targets stay inside the deployment** (rule 10).
   Hosted scraping services (Apify, SociaVault, RapidAPI and similar) receive the list of monitored accounts, so they are rejected.
2. **Every scraper is assumed to break.**
   A break is detected within one hour, the adapter reports `DEGRADED` with a reason, and the analyst sees the reason.
   An adapter never returns nothing without saying why.
3. **Discovery is separate from fetch.**
   Finding new items uses the cheapest and safest call available.
   Full content, comments and media are fetched only for new items, and only as priority allows.
4. **Budgets are explicit.**
   Every quota, account and IP address has a budget in Redis, charged before the call, the same pattern as the X spend guard (rule 11).
5. **No new setting without compose forwarding.**
   Every setting this plan adds goes into `settings.py`, the compose `environment:` block and `.env.example` in the same change.

### Evidence comes from legal process

A scraper produces intelligence, not court evidence.
LEA users obtain evidence through legal process: Meta's Law Enforcement Portal, Google's law enforcement request process, or India's Sahyog portal.
The UI says this on items from these three platforms.
Anveshak prepares the request package for that process; see "Legal request package" below.

### Platform clients are owned

Anveshak does not depend on an unmaintained open-source library for a platform client.
`instagrapi` is forked into the repository and maintained by us.
The Facebook client is written by us.
1 to 2 engineers own these clients and track platform app changes.
A client change that a canary detects is a planned maintenance task, not an incident.

### Scale is set by staffing

Each burner account and each exit needs operations work.
For Instagram and Facebook, each deployment agrees its scale target with its customer from the size of its operations team.
The numbers in "Platform designs" are starting points for a small team.

## Architecture

```
                     priority scheduler (per Source tier, per platform budget)
                                       |
          +----------------------------+----------------------------+
          |                            |                            |
   YouTube adapter              Instagram adapter           Facebook adapter
   (API + RSS, rung 1)          (rung 2, then rung 3)       (browser, rung 2, then rung 3)
          |                            |                            |
          |                     identity pool  <--------------------+
          |                     (accounts, sessions, budgets)       |
          |                            |                            |
          +----------------------> egress pool <--------------------+
                                (Indian mobile IPs, sticky leases)
                                       |
                                   RawItem -> ingest (unchanged)

   media worker: yt-dlp + PO token sidecar + Whisper fallback, through egress pool
   canaries: one per platform per rung, every 30 to 60 minutes, write adapter health
```

The adapters keep the `SourceAdapterBase` contract and keep producing `RawItem`.
Ingest, dedup (rule 3), the quality verdict (rule 13) and everything downstream do not change.

## Shared components

### Egress pool

The IP address now decides access more than any other signal.
YouTube rejects many requests from datacenter addresses before it checks anything else.

- The pool is a farm of 4G or 5G USB modems with Indian SIM cards, on the deployment hardware.
  Mobile carrier addresses are shared by many phones behind carrier NAT, so platforms trust them most.
  Nothing leaves the deployment boundary.
- Each modem exposes a local SOCKS5 or HTTP proxy.
- A worker leases one exit for a fixed period.
  An account is pinned to one exit for its life, because an account that moves between addresses is flagged.
- A lease records the exit, the holder, the platform and the start time in Redis.
- An exit that returns repeated blocks goes to cooldown, and the modem reconnects to get a new carrier address.
- Health per exit is visible in the operator view.

Rejected: commercial residential proxy networks.
Many of them source their addresses from devices whose owners did not knowingly consent.
That is not acceptable for a government product.

### Identity pool

Instagram and Facebook use the identity pool.
YouTube does not need one.

- One record per burner account: platform, encrypted credentials, saved session, device fingerprint, pinned exit, daily budget, state, and history.
- States: `warming`, `active`, `cooling`, `challenged`, `banned`, `retired`.
- A new account stays `warming` for a configured number of days, with normal activity and no collection.
- A worker leases an `active` account, uses it within its budget, and returns it with the outcome.
- A challenge or ban moves the account out of rotation and alerts an operator.
  No code path retries a challenged account automatically.
- Credentials come from env vars or a mounted secret, never from the repository.
- Account supply is an operations task with a written runbook, not code.

### Priority scheduler

- Each Source gets a collection tier: `hot`, `normal` or `cold`.
  Proposed intervals are 15 minutes, 2 hours and 24 hours, set in `settings.py`.
- The scheduler divides each platform's budget (API quota, account calls, exit time) across Sources by tier.
- When a budget runs out, `cold` Sources wait first, and the shortfall is logged at INFO with the platform and the number of Sources delayed.
- This extends the existing per-adapter scheduling.

### Canaries

- Each platform has one or two public test targets per rung, set in config.
- A canary reads them every 30 to 60 minutes through the same code path that real collection uses.
- A failed canary sets the adapter to `DEGRADED` with the failing rung and the error, through the health path in `docs/source_health_plan.md`.
- The canary also measures the real per-IP and per-account limits.
  Budgets are tuned from these measurements, not from guesses.

### Media worker

- `yt-dlp` is installed in the vision worker image and pinned.
- A PO token provider (`bgutil-ytdlp-pot-provider`) runs as a sidecar container.
  YouTube now requires a PO token for many requests.
- All downloads go through the egress pool.
- When a video has no captions, Whisper transcribes the audio locally.
  The model size and device come from `settings.py` (rule 6), and `hardware.md` records the CPU and GPU choices.
- Download stays on demand or priority-driven.
  Bulk download of every video is out of scope.

### Legal request package

The analyst selects accounts or content items and asks Anveshak for a request package.
The package holds what a platform's law enforcement process asks for:

- Account URLs and platform account IDs.
- The content items, with Capture Time, Publication Time and content hashes.
- The Provenance Chain for each item.
- The legal basis and the requesting officer, entered by the analyst.

Anveshak never submits the request itself.
An authorised officer submits it through Sahyog, Meta's Law Enforcement Portal or Google's process.
The package is generated as an ARQ job and stored immutably, like a Report (rule 4).
Each package carries `labels` (rule 2), and every package generation is written to the audit trail.

## Platform designs

### YouTube

| Step | Method | Cost |
|---|---|---|
| Find new videos | channel RSS feed, `https://www.youtube.com/feeds/videos.xml?channel_id=UC...` | 0 quota units |
| Metadata and statistics | `videos.list`, 50 videos per call | 1 unit per call |
| Comments | `commentThreads.list`, only for `hot` Sources | 1 unit per video |
| Keyword search | `search.list`, a short configured list of keywords | 100 units per call |
| Channel resolution | `channels.list` with `forHandle`, cached in the Source row | 1 unit, once |
| Transcript | `yt-dlp` subtitles in every available language, Whisper if none | 0 units, uses egress pool |

- Moving discovery from `playlistItems.list` to RSS removes the largest per-poll cost.
  With 9,000 units per day, metadata lookups can cover about 450,000 videos per day.
- Apply for a quota extension through Google's YouTube API audit form.
  Creating many Google Cloud projects to multiply quota breaks Google's terms and is not done.
- Transcripts record their kind: `manual`, `auto` or `asr` (Whisper).
- Expected scale: thousands of channels.

### Instagram

- **Rung 2, logged out:** read public profiles through the web endpoints that need no login, through the egress pool.
  These return each profile's recent posts and the bio.
  The per-IP limit sets the capacity.
- **Rung 3, logged in:** hashtag search, older posts and carousel details use our fork of `instagrapi` with an account from the identity pool.
  Each account keeps one saved session and one device fingerprint for its life.
- Comments are collected only for `hot` Sources, and only on rung 3.
- Expected scale: hundreds of profiles.
  More capacity needs more exits and more accounts, and each adds operations work.

### Facebook

- No maintained Python library is known to work.
  Before Phase 5 starts, a spike checks `facebook-scraper` and its forks against live public Pages.
  If one works, we fork it and own it.
  If none works, the adapter uses Playwright browser workers.
- **Rung 2, logged out:** a browser with a persistent profile reads public Pages through the egress pool.
- **Rung 3, logged in:** a browser profile bound to one identity pool account reads further posts on public Pages and public Groups.
- No keyword search.
- Browser workers run in their own deployment with their own CPU and memory limits, so they cannot starve the analyst workers.
- Expected scale: tens to low hundreds of Pages.
- Meta Content Library is Meta's official research access.
  As far as public documentation shows, it accepts academic and research institutions, not government monitoring, so this plan does not depend on it.

## Phases

Each phase ends only when its exit criteria are met on the live stack, not only in tests.

### Phase 0: fix and observe

1. Fix defects 1 to 8 from the current state list.
2. Add canaries for YouTube and Instagram.
3. Record the access rung on each `RawItem` from these adapters.

Exit criteria:
- "Analyse Video" completes for one public video.
- A Hindi video with Hindi captions stores a Hindi transcript.
- An Instagram restart reuses the saved session without a password login.
- Each adapter reports `HEALTHY` or `DEGRADED` with a reason.

### Phase 1: YouTube at scale

1. Discovery through channel RSS feeds.
2. Store the resolved channel ID on the Source.
3. Subtitles through `yt-dlp` in all languages, with the PO token sidecar.
4. Whisper fallback for videos with no captions.
5. Collection tiers and the priority scheduler for YouTube.
6. Submit the quota extension request.

Exit criteria:
- 1,000 channels polled for 7 days within quota.
- Transcript coverage measured per language, and recorded in this plan.

### Phase 2: legal request package

This phase needs no scraping, so it carries no ban risk.
It can run in parallel with Phase 1.

1. Confirm with an agency user the exact fields that Sahyog, Meta's Law Enforcement Portal and Google's process ask for.
2. Package model with `labels`, and a migration.
3. ARQ job that builds the package, and an API route that enqueues it.
4. UI action on accounts and content items.
5. Audit trail entry for every package.

Exit criteria:
- An agency user confirms that a generated package holds everything the platform form asks for.
- A package, once generated, cannot be changed.

### Phase 3: egress pool, identity pool and legal review

1. Egress pool service with leases, cooldown and per-exit health.
2. Identity pool with states, leases, budgets and quarantine.
3. Operator view for exits and accounts.
4. Account supply runbook.
5. Fork `instagrapi` into the repository, with its own tests and a pinned upstream base.
6. Legal review of the access ladder, rung 3 in particular, for each deployment.
7. ADR for the access ladder and the rejection of hosted scraping services and foreign vendors.

Exit criteria:
- Two workers can never hold the same account or the same sticky exit.
- A challenged account leaves rotation and alerts within one poll.
- A blocked exit goes to cooldown and returns with a new carrier address.
- Written legal sign-off for rung 3. Without it, Phases 4 and 5 run on rung 2 only.
- ADR merged.

### Phase 4: Instagram

1. Logged-out profile reading through the egress pool.
2. Logged-in reading through the identity pool for hashtags, older posts and carousels, if Phase 3 signed off rung 3.
3. Comments for `hot` Sources.

Exit criteria:
- 200 profiles collected for 14 days with no banned account.
- Measured per-IP and per-account limits recorded in this plan.

### Phase 5: Facebook

1. Spike: test `facebook-scraper` and its forks against live public Pages, and record the result in this plan.
2. Our own client: a fork if the spike found a working library, otherwise browser workers.
3. Logged-out Page reading, then logged-in reading through the identity pool if Phase 3 signed off rung 3.

Exit criteria:
- 50 public Pages collected for 14 days.
- Breakage detected by canary within one hour in a forced test.

### Phase 6: staffing and operations

1. UI notice that items from these platforms are intelligence, not evidence.
2. Client maintenance rota for the forked and owned clients.
3. Per-deployment scale target, agreed with the customer from the operations team size.

Exit criteria:
- A named owner for each platform client.
- A written scale target for each deployment.

## Test matrix

| Area | Unit | Contract | Integration | Live |
|---|---|---|---|---|
| RSS discovery parsing | feed fixtures, malformed feeds | | | canary |
| Quota guard and budgets | Lua script, cap edge | | Redis | |
| Transcript language and kind | mocked `yt-dlp` output | | | Hindi canary video |
| Whisper fallback | mocked model | | vision container | one video with no captions |
| Egress lease | | | Redis, concurrent leases | modem reconnect |
| Identity pool states | every transition | no automatic retry on `challenged` | Redis | |
| Instagram session persistence | mocked `instagrapi` | | | restart test |
| Facebook browser worker | page fixtures | | Playwright in container | canary Page |
| Scheduler tiers | budget division | | | 7-day run |
| Settings forwarding | | every new setting in compose | | |
| Legal request package | package fields, immutability | `labels` present | ARQ job, audit trail entry | agency user review |
| Forked platform clients | fork's own tests | | | canary |

## Risk register

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| Platform changes break a scraper | certain | collection stops on one rung | canaries, `DEGRADED` with reason, fallback to a lower rung |
| Accounts banned | high | lost capacity | warming, low budgets, pinned exits, quarantine |
| Mobile carrier blocks or throttles a SIM | medium | lost exit | several carriers, cooldown, spare SIMs |
| YouTube PO token method changes | medium | downloads and subtitles fail | pinned versions, canary, Whisper still works on downloaded audio |
| Quota extension refused | medium | lower YouTube scale | RSS discovery keeps the base cost near zero |
| Legal review rejects rung 3 | medium | no Instagram hashtags, less Facebook | design works with rungs 1 and 2 only, legal request package covers named targets |
| Platform sues Garud as the vendor | medium | injunction, damages, reputation | legal review before rung 3, logged-out first, no fake-account scale beyond the agreed target |
| Forked client falls behind the platform app | high | rung 3 stops for one platform | named owner, canary, maintenance rota |
| Operations team too small for the account pool | high | bans rise, capacity falls | scale target set from staffing, not from code |
| `facebook-scraper` is dead | high | Phase 5 needs a browser | spike first, browser design ready |
| Browser workers starve the stack | medium | slower analysis | separate deployment with resource limits |

## Open questions

1. How many exits and accounts can each deployment operate, given its hardware and its operations team?
2. Which carriers give the most stable Indian mobile addresses for this load?
3. Does a customer need comment collection on Instagram and Facebook, or are posts enough?
4. Does the YouTube channel RSS feed still work on the live platform?
   This was true at the time of writing, but it must be checked before Phase 1.
5. Do the logged-out Instagram web endpoints still return recent posts?
   This must be checked before Phase 4.
6. Which fields do Sahyog, Meta's Law Enforcement Portal and Google's process require today?
   An agency user must confirm this before Phase 2 builds the package model.

## Sources

- [yt-dlp PO Token Guide](https://github.com/yt-dlp/yt-dlp/wiki/PO-Token-Guide)
- [bgutil-ytdlp-pot-provider](https://pypi.org/project/bgutil-ytdlp-pot-provider/)
- [Meta Content Library and API](https://transparency.meta.com/researchtools/meta-content-library)
- [Meta Content Library: get access](https://developers.facebook.com/docs/content-library-and-api/get-access)
- [Facebook Scraper GitHub: what still works (vendor blog)](https://thunderbit.com/blog/facebook-scraper-github-guide)
- [Meta: Leading the Fight Against Scraping-for-Hire](https://about.fb.com/news/2023/01/leading-the-fight-against-scraping-for-hire/)
- [CNBC: Meta sues Voyager Labs](https://www.cnbc.com/2023/01/12/meta-sues-voyager-labs-over-scraping-user-data.html)
- [Engadget: Voyager Labs and 600,000 accounts](https://www.engadget.com/meta-lawsuit-data-scraping-facebook-instagram-voyager-labs-180139048.html?src=rss)
- [MIT Technology Review: Meta surveillance-for-hire report, 2021](https://www.technologyreview.com/2021/12/16/1042652/facebook-says-50000-users-were-targeted-by-cyber-mercenary-firms-in-2021/amp/)
- [NBC News: Meta bans private spy firms](https://www.nbcnews.com/tech/social-media/facebooks-parent-company-bans-six-private-spy-firms-facebook-instagram-rcna8993)
