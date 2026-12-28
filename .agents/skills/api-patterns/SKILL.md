---
name: api-patterns
description: "FastAPI route and WebSocket patterns. Covers WebSocket auth by query-param token verified before the socket is used and re-checked for its life, webhook fire-and-forget that never blocks primary delivery, and additive backfill through a join table. Use when writing API routes, WebSocket handlers, webhooks, or backfill logic."
---

# API Patterns

Consolidated from 3 learned instincts. WebSocket auth, webhooks, and backfill strategy.

## WebSocket JWT Authentication

FastAPI `Depends(get_current_user)` does NOT work on WebSocket handlers.
Browsers don't send `Authorization` header on WebSocket upgrade.

Correct pattern: token as query parameter, checked by the same `authenticate_token()` REST uses (revocation included) BEFORE the socket is registered or sent anything:
```python
@router.websocket("/ws/{session_id}")
async def my_websocket(
    websocket: WebSocket, session_id: str,
    token: str = Query(...),
    redis: Any = Depends(_ws_redis),
):
    try:
        payload = await authenticate_token(token, redis)
    except TokenRefusedError as refused:
        # accept() only so the close code reaches the browser
        await websocket.accept()
        await websocket.close(code=CLOSE_CODE[refused.reason])
        return
    await websocket.accept()  # the real accept, ONLY after auth passes
```

A close before `accept()` is answered as an HTTP 403 handshake rejection, which a browser reports as close code 1006, the same as a network drop.
The client cannot tell it was refused and reconnects forever.
So a refused socket is accepted and closed at once, with nothing sent and nothing registered.

A token checked only at connect outlives its expiry and logout.
Re-check revocation before every keep-alive ping and close at the token's `exp` (issue #87).

**Rule:** Every WebSocket handler must authenticate the token before it registers the socket or sends it anything, and keep checking it for the life of the socket.
See: `.agents/skills/learned/references/websocket-auth-pattern.md`

## Webhook Fire-and-Forget

Secondary notifications (webhook, email) must never block primary delivery (WebSocket).

Pattern: webhook function catches all exceptions AND caller wraps in try/except.
Short timeout (10s). Returns bool, caller ignores result. Delivery marking always runs.
```python
await broadcast_signal(payload)  # primary
try:
    await send_webhook(payload)  # secondary, never raises
except Exception:
    pass
await conn.execute(SQL_MARK_DELIVERED, ...)  # always runs
```
See: `.agents/skills/learned/references/webhook-fire-and-forget.md`

## Additive Backfill via Join Table

When backfilling content into topics/trackers, use a many-to-many join table
(`topic_content_items`, `tracker_content_items`) rather than UPDATE on the
primary table. Preserves UNIQUE constraints and allows an item to belong to
multiple topics/trackers.

Pattern: `INSERT INTO join_table (parent_id, item_id) ... ON CONFLICT DO NOTHING`
See: `.agents/skills/learned/references/additive-backfill-join-table.md`

## Adapter authenticate() Must Catch All Connection Errors

Every adapter's `authenticate()` must convert ALL platform-specific exceptions
to `AdapterAuthError`. The worker startup loop in `jobs.py` only catches
`AdapterAuthError` — any other exception crashes the entire worker, preventing
ALL adapters from registering (not just the failing one).

Catch: `ConnectionError`, `TimeoutError`, `OSError`, plus platform-specific errors.
See: `.agents/skills/learned/references/adapter-auth-must-catch-connection-errors.md`
