---
name: social-platforms
description: "Social platform adapters and sidecars. Covers X posts sourced to their author account, Baileys version override for WhatsApp, Redis-buffered sidecar bridges for non-Python SDKs, Telethon peer ID extraction, social URLs resolved to handles, source page as link discovery, and YouTube API key param limits. Use when working on Telegram, WhatsApp, YouTube, X, Bluesky, or Reddit collection."
---

# Social Platform Patterns

8 instincts. Platform adapters, sidecars, and social URL extraction.

## X Source Is the Posting Account

- X recent search is keyword-based, so no analyst registered the accounts it returns.
  A stand-in `source_handle` (the adapter id) matched no row and ingest dropped every tweet, after the spend guard charged
- The source is the author, keyed by id: `https://x.com/i/user/{author_id}`, name `@username`.
  Search expands `author_id` with `user_fields=["username", "name"]`; `author_handle` goes in labels for the coordination detectors
- `registers_sources = True` on the adapter makes ingest create the row (deterministic `uuid5` id, `creation_score`, `org_sources` link).
  Channel adapters stay False: an unknown handle there is still a drop, counted in `social_ingest_source_dropped_total{reason}`
- Lookup is org-scoped: own org's registered row wins, else the shared discovered row; another org's registered row is never linked
- Rename follows the account only while `name = labels.discovered_name`, so analyst names are kept
- Display name stripped of Cc/Cf characters and capped
- Guard charges `X_MAX_RESULTS * (1 + X_USER_READ_UNITS)`, the worst case of one author per tweet
- Bluesky has the same defect, still open
  See: `docs/adr/0014-x-source-is-the-posting-account.md`, `.agents/skills/learned/references/placeholder-source-handle-drops-every-item.md`

## Baileys 405 — Version Override

- WhatsApp rejects Baileys 6.x handshake (Oct 2025+). Override version array:
  `version: [2, 3000, 1033893291], browser: ["Anveshak OSINT", "Chrome", "145.0.0"]`
  Temporary workaround — WhatsApp may rotate accepted versions
- Baileys 6.6.0 better than 6.7.x for initial pairing. Pairing code fallback when QR fails
  See: `.agents/skills/learned/references/baileys-405-version-override.md`

## Sidecar Bridge + Redis Buffer

- Platform SDK in different language → sidecar: `Platform API → Sidecar (Node.js) → RPUSH Redis → Python LPOP`
  Python adapter implements `SourceAdapterBase.collect()`, drains buffer instead of calling API
- RPUSH + LTRIM caps buffer. Logout sentinel `{"_type": "logout"}` → AdapterAuthError → circuit breaker
  Pre-collect `/health` check prevents silently draining empty buffer
  Pydantic-validate every LPOP'd JSON before yielding RawItem
- Pitfalls: flush stale sentinels after re-pairing (`DEL anveshak:whatsapp:buffer`);
  sequential adapter loop hangs block other adapters; volume permissions (root vs non-root)
  See: `.agents/skills/learned/references/sidecar-bridge-redis-buffer.md`

## Telethon Peer ID Extraction

- `message.forward.from_id` returns `TypePeer` object, not int. `str()` produces repr:
  `"PeerChannel(channel_id=123456)"` — silently corrupts stored IDs, downstream matches nothing
  Use `telethon.utils.get_peer_id()` or type-specific attribute (`peer.channel_id`)
  Never `str()` on Telethon TL objects expecting plain values
  See: `.agents/skills/learned/references/telethon-peer-id-extraction.md`

## Social URLs → Handles, Not Domains

- `t.me/username` → TELEGRAM_HANDLE, not URL_DOMAIN. Domain-level = noise hub nodes in graphs
  Dict routing table: domain → (identifier_type, noise_paths frozenset)
  Skip functional paths per platform (share, joinchat, login, explore, reels)
  Non-social URLs: full domain+path via `_normalize_url_path()`, not bare domain
  See: `.agents/skills/learned/references/telegram-url-to-handle.md`

## Source Page Is Discovery, Not Content

- When `scraper_follow_links=True`, source URL fetched for link discovery ONLY — never stored as content_item
  Homepage always passes quality gates (has text, reasonable ratio) — only architectural knowledge distinguishes it
  When `scraper_follow_links=False`, source URL IS direct article — preserve store behavior
  See: `.agents/skills/learned/references/scraper-source-page-not-content.md`

## YouTube API Key vs OAuth

- API key = read-only, no user context. `mine` and `forMine` params INVALID — returns 400
  Only use `id` (channel ID) or `forHandle` with API key auth
  `search.list` works but costs 100 units — avoid
  See: `.agents/skills/learned/references/youtube-api-key-vs-oauth-params.md`

## YouTube Channel ID Over Handle

- `forHandle` API unreliable for channels without verified custom `@handle` (especially smaller/regional)
  Prefer channel ID (`UCxxxx`) — always works. Resolve name → ID via `search.list` once, cache in Redis
  Log `channel_not_found` so analyst knows to retry with ID
  See: `.agents/skills/learned/references/youtube-channel-id-not-handle.md`