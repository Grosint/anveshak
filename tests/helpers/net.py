"""Network stand-ins for tests that run real jobs through the guarded fetch path.

The fetch path resolves the host, connects to the address it approved and
revalidates each redirect hop, so a test fixes the transport that answers and
the resolver's answer rather than replacing the client.
"""

from __future__ import annotations

import contextlib
import uuid
from datetime import UTC, datetime
from email.utils import format_datetime
from unittest.mock import AsyncMock, patch

import httpx

_REAL_ASYNC_CLIENT = httpx.AsyncClient

# Long enough that the feed body is the article, and dated, so the poll never
# fetches the entry's page and the only request is the feed itself.
_BODY = "A full article body served in the feed, long enough to keep. " * 30


def rss_feed(*, entries: int = 1) -> bytes:
    pub = format_datetime(datetime(2026, 11, 21, 9, 0, tzinfo=UTC))
    items = "".join(
        f"<item><title>Story {i}</title>"
        f"<link>https://health-feed.example.com/story-{uuid.uuid4().hex[:8]}</link>"
        f"<pubDate>{pub}</pubDate><description>{_BODY} {i}</description></item>"
        for i in range(entries)
    )
    return (
        '<?xml version="1.0"?><rss version="2.0"><channel><title>Health feed</title>'
        f"{items}</channel></rss>"
    ).encode()


@contextlib.contextmanager
def serve(handler):
    """Answer every guarded fetch with handler, and resolve every host publicly."""

    def _factory(*args, **kwargs):
        kwargs.pop("proxy", None)
        kwargs.pop("mounts", None)
        return _REAL_ASYNC_CLIENT(*args, transport=httpx.MockTransport(handler), **kwargs)

    with (
        patch("anveshak.net.safe_fetch.httpx.AsyncClient", new=_factory),
        patch(
            "anveshak.net.url_safety._resolve_host",
            new=AsyncMock(return_value=["93.184.216.34"]),
        ),
    ):
        yield


def serve_feed(body: bytes):
    return serve(lambda request: httpx.Response(200, content=body))


def serve_connect_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    return serve(handler)
