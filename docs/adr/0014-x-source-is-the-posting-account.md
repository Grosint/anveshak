# ADR 0014: An X post's source is the account that posted it

- Status: Accepted
- Date: 2026-11-21
- Applies: rule 11 (X spend guard), rule 2 (labels), rule 14 (JSONB objects), ADR 0004 (source baseline)

## Context

`XPollingAdapter` searches X by topic keyword rather than by account.
It set every tweet's `source_handle` to its own adapter id, `x-polling-v1`.
`ingest_raw_item` resolves a handle to a `sources` row and drops the item when none matches.
No row has that handle, so every tweet was dropped as `social.ingest.unknown_source`.
The spend guard charges before the search, so every poll of every topic spent up to `X_MAX_RESULTS` reads and stored nothing.
The defect was latent only because `X_ADAPTER_ENABLED=false` on every deployment.

A single placeholder row named `x-polling-v1` would make the drops stop, and it was rejected.
`independent_source_count` counts distinct `source_id` values in a cluster.
One shared row would count every X account as one source, however many independent accounts carried a story.
The signal engine would then treat X as one voice.

## Decision

**The source of a tweet is the account that posted it, keyed by author id.**
A username can change and an author id cannot, so the key survives a rename.
`url_or_handle` is `https://x.com/i/user/{author_id}`, which is also a working link to the account.
The name is `@username`, or `@username (display name)` when the two differ.
The account owner writes the display name, so control and format characters, including bidirectional overrides and zero-width characters, are removed and the length is capped at 100.
The display name never stands alone: without a username X would issue, the name is `X user {author_id}`.
`author_id` and `author_handle` go in the item's labels as they do for other platforms.
`manufactured.py` and `detection.py` count distinct `author_handle`, so without it they never see X.

**The author comes from the same search call.**
The search requests `expansions=["author_id"]` and `user_fields=["username", "name"]`, and builds a map from `includes["users"]`.
An author missing from `includes` keeps the tweet under the name `X user {author_id}`, logged as `x.author.not_expanded`.
A tweet with no `author_id` has no source to attach to, and is skipped as `x.tweet.no_author`.

**The spend guard charges for the authors too.**
X bills $0.005 per post read and $0.010 per user read.
Its pricing does not say whether an expanded author is billed as a user read, so the guard charges as if it is.
`X_USER_READ_UNITS`, default 2, is the number of post-read units one user read costs, and `X_MONTHLY_READ_CAP` is in post-read units.
A call is charged `X_MAX_RESULTS * (1 + X_USER_READ_UNITS)` before it is made, the worst case of every tweet by a different author.
The charge is not refunded afterwards, because the guard cannot see what X billed.
If the X Developer Console shows that expansions are free, `X_USER_READ_UNITS=0` corrects the charge with no code change.
An invariant test holds that one call always fits the cap.

**Only a search adapter registers sources.**
`SourceAdapterBase.registers_sources` is False by default and True on `XPollingAdapter` only.
Reddit, Telegram, YouTube, Instagram and WhatsApp collect from sources an analyst registered, so an unknown handle on them is still a drop.
Every drop increments `social_ingest_source_dropped_total{platform, reason}`, with reason `unknown_source`, `source_inactive`, `topic_has_no_org` or `source_vanished`.
Each is an item whose reads may already be paid.
A contract test refuses a registering adapter that yields its own id, its platform or a setting value as a handle, and refuses one with no driver in the test.

**Ingest gets or creates the source, in the transaction of the content insert.**
The lookup is scoped to the topic's org, and two kinds of row are usable.
A row the org already sees through `org_sources` wins, so a source its analysts registered by hand is used as it is.
Otherwise the shared discovered row is used.
A row another org registered by hand is never used or linked, because its name and score are that org's own, and linking it would show them to this org.
That account is served by the discovered row instead.
On a miss, the row is inserted with `id = uuid5(NAMESPACE_URL, "anveshak:source:{platform}:{url_or_handle}")` and `ON CONFLICT (id) DO NOTHING`.
Two workers that discover one account write one row, with no migration and no unique index on the handle.
The starting score comes from `creation_score`, the one resolution point ADR 0004 set for every creation path: the rubric baseline for an assessed account, neutral otherwise.
A rubric baseline is written to `credibility_audit_log` in the same transaction, as the API does, so the reason a source starts away from neutral is on record.
The social image therefore carries the rubric, and the worker mounts it read-only as the API does.
The row's labels are the standard object plus `discovered_by` naming the adapter, and its `org_id` is the topic's org, since the column is NOT NULL.
A topic with no org registers nothing, logged as `social.ingest.source_not_registered`.

The lookup returns switched-off rows too, and an item whose source is switched off is dropped as `social.ingest.source_inactive`.
The row is also re-read by id after the insert, which catches a row switched off between the lookup and the insert.
Switching an account off therefore stays in force against rediscovery.
A discovered row is shared, so switching it off in one org switches it off in every org, as for any global source.

On every hit, the org is linked in `org_sources`, so a second org that meets the account sees it as well.
A rename by the account is followed only on a discovered row whose name is still the one the worker wrote, recorded in `labels.discovered_name`.
A name an analyst gave, on a row they registered or on a discovered row they renamed, is never overwritten by what the account calls itself.
The fallback name `X user {author_id}` never replaces a real one.
These guards are in the SQL as well as before it.

**No `topic_sources` link.**
`topic_sources` holds the sources an analyst chose for a topic.
An account that a keyword search happened to return is not one of them, and linking it would grow the topic's source list on every poll.
The item still carries `topic_id`, which is what every topic read path uses.

## Consequences

Each X account counts as one independent source, which is what the signal engine needs from X.
It also means a swarm of sockpuppet accounts can push a cluster past its threshold.
The coordination detectors are the defence, and they see X because `author_handle` is now in the labels.

The Sources page lists every X account the search meets, so it grows with use.
A discovered account can be switched off like any other source, and stays off.

An analyst who registered an account as `@username` rather than by its account URL gets a second, discovered row for the same account.
The two do not merge, because the handle forms differ.
Registering X accounts by `https://x.com/i/user/{id}` avoids it.

Bluesky has the same placeholder defect and is out of scope here.
It needs the same treatment: its source is the posting account, keyed by DID.
