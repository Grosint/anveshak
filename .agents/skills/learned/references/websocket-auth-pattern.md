# Pattern: WebSocket JWT Authentication (FastAPI)

## When to load: any WebSocket endpoint that must be authenticated

---

## The trap

FastAPI's `Depends(get_current_user)` does NOT work on WebSocket handlers.
`HTTPBearer` reads the `Authorization` header, which browsers do not send
on WebSocket upgrade requests. The handler silently skips auth if you copy
the REST pattern.

## Correct pattern: token as query parameter

```python
@router.websocket("/ws/{session_id}")
async def my_websocket(
    websocket: WebSocket,
    session_id: str,
    token: str = Query(..., description="Bearer JWT token"),
    redis: Any = Depends(_ws_redis),
):
    try:
        payload = await authenticate_token(token, redis)  # same check as REST
    except TokenRefusedError as refused:
        await websocket.accept()  # only so the close code reaches the browser
        await websocket.close(code=CLOSE_CODE[refused.reason])
        return

    await websocket.accept()   # the real accept, ONLY after auth passes
    ...
```

## Second trap: a close before accept never reaches the browser

Closing the socket before `accept()` makes the server reject the handshake with HTTP 403.
The browser reports that as close code 1006, the same as a network drop, so a client with back-off reconnects forever.
Accept, then close with the code; send nothing and register nothing first.
`tests/integration/test_signal_delivery.py` pins this through a real ASGI handshake.

## Third trap: a token checked only at connect

The socket outlives the token's expiry and logout, and keeps receiving data.
Re-check revocation before every keep-alive ping, and close at the token's `exp`.
See `_hold_until_token_ends` in `services/api/anveshak/api/routes/signals.py` (issue #87).

## What NOT to do

```python
# WRONG — accept() before auth check
async def bad_websocket(websocket: WebSocket, ...):
    await websocket.accept()   # connection open before we know who this is
    token = await websocket.receive_text()   # too late — connection already logged
    ...

# WRONG — using Depends(get_current_user)
# FastAPI silently ignores Depends on WebSocket handlers in some versions
async def bad_websocket(
    websocket: WebSocket,
    user: dict = Depends(get_current_user),   # MAY NOT FIRE
):
    ...
```

## Client usage

```javascript
// Connect with token in query string
const ws = new WebSocket(
  `ws://api/signals/ws/${sessionId}?token=${jwtToken}&since=${lastSeen}`
);
```

## Close codes

| Code | Meaning | Workbench action |
|------|---------|------------------|
| 4001 | Invalid token | Sign out |
| 4002 | Token expired | Sign out |
| 4003 | No organisation in token | Stop, no reconnect |
| 4004 | Token revoked | Sign out |
| 1000 | Normal close | Reconnect with back-off |

The API and `frontend/src/contexts/ws.ts` declare these separately; `tests/contracts/test_ws_close_codes.py` keeps them equal.

## Phase-check rule

**Every WebSocket handler must authenticate the token before it registers the socket or sends it anything, and keep checking it for the life of the socket.**
