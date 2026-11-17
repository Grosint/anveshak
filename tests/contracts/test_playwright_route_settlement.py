"""Contract: the browser route guard settles every route it is handed.

Playwright's BrowserContext._on_route awaits RouteHandler.handle, which waits on
a future that Route settles only when the call resolving the route succeeds.
When continue_() raises because the page, context or browser closed mid-flight,
nothing settles it, and the scrape worker logged "Task was destroyed but it is
pending!" for every such route. The guard settles it with fallback().

The unit tests in tests/unit/test_browser_address_guard.py check that the guard
calls fallback(). This test checks that, in the installed Playwright, doing so
actually settles the route: it drives Playwright's own RouteHandler.handle,
Route.continue_, Route._handle_route and Route.fallback, and replaces only the
call that would go over the wire to the browser. A Playwright upgrade that
changes how a route is settled fails here rather than in the worker's logs.

The race is not reproduced against a real browser here: it needs a close to
land while a continue is already in flight, which a test cannot time.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

pytestmark = pytest.mark.contract

_SETTLE_TIMEOUT_S = 2.0


async def _approve(url: str) -> Any:
    from anveshak.net.url_safety import ResolvedTarget

    return ResolvedTarget(url=url, hostname="example.com", address="93.184.216.34")


async def _refuse(url: str) -> Any:
    return None


def _route_whose_browser_closed(url: str) -> Any:
    """A real Playwright Route whose wire calls fail as a closed target's do."""
    from playwright._impl._errors import TargetClosedError
    from playwright._impl._network import Request, Route, SerializedFallbackOverrides

    class _Request:
        """Carries Playwright's own override bookkeeping, without a channel."""

        _apply_fallback_overrides = Request._apply_fallback_overrides

        def __init__(self) -> None:
            self.url = url
            self._fallback_overrides = SerializedFallbackOverrides()

    class _ClosedRoute(Route):
        def __init__(self) -> None:  # no channel: nothing here reaches a browser
            self._handling_future = None
            self._did_throw = False
            self._request = _Request()

        @property
        def request(self) -> Any:
            return self._request

        async def _inner_continue(self, is_fallback: bool = False) -> None:
            raise TargetClosedError()

        async def _race_with_page_close(self, future: Any) -> None:
            future.close()
            raise TargetClosedError()

    return _ClosedRoute()


def _playwright_handler(handler: Any) -> Any:
    from playwright._impl._helper import RouteHandler

    return RouteHandler(base_url=None, url="**/*", handler=handler, is_sync=False)


async def test_an_approved_route_whose_continue_failed_is_settled() -> None:
    from anveshak.scraper.fetch import browser_route_guard

    route = _route_whose_browser_closed("https://example.com/a")
    handled = await asyncio.wait_for(
        _playwright_handler(browser_route_guard(_approve)).handle(route),
        timeout=_SETTLE_TIMEOUT_S,
    )

    # False hands the route on: _on_route then tries its own default continue,
    # inside a try/except of its own, and the task finishes.
    assert handled is False


async def test_a_refused_route_whose_abort_failed_is_left_unsettled() -> None:
    """Pins the trade-off: a failed refusal is never handed back, because
    _on_route's default continue would send the refused request."""
    from anveshak.scraper.fetch import browser_route_guard

    route = _route_whose_browser_closed("http://ollama:11434/")
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(
            _playwright_handler(browser_route_guard(_refuse)).handle(route),
            timeout=0.2,
        )
