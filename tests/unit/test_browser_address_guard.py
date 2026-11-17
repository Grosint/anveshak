"""The browser's own requests are judged too (issue #55).

Crawl4AI drives Playwright, which resolves names and follows redirects inside
its own process, so the httpx-side guard never sees those requests. A page-level
route guard is the in-process control; egress policy is the one outside it.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable
from unittest.mock import AsyncMock, patch

import pytest

pytestmark = pytest.mark.unit


class _Request:
    def __init__(self, url: str) -> None:
        self.url = url


class _Route:
    """A Playwright route double, recording which way it was resolved."""

    def __init__(self, url: str) -> None:
        self.request = _Request(url)
        self.aborted = False
        self.continued = False
        self.fallbacks = 0

    async def abort(self) -> None:
        self.aborted = True

    async def continue_(self) -> None:
        self.continued = True

    async def fallback(self) -> None:
        self.fallbacks += 1


_CLOSED = "Target page, context or browser has been closed"


class _ClosedOnContinue(_Route):
    async def continue_(self) -> None:
        raise RuntimeError(_CLOSED)


class _ClosedOnAbort(_Route):
    async def abort(self) -> None:
        raise RuntimeError(_CLOSED)


class _Context:
    """A browser context double. A plain AsyncMock would answer every marker
    attribute truthily and so look guarded before anything was installed."""

    def __init__(self, **side_effects: Any) -> None:
        self.route = AsyncMock(side_effect=side_effects.get("route"))
        self.add_init_script = AsyncMock(side_effect=side_effects.get("add_init_script"))
        self.route_web_socket = AsyncMock(side_effect=side_effects.get("route_web_socket"))


_Hook = Callable[..., Awaitable[Any]]


@pytest.fixture
async def page_hook() -> _Hook:
    """The on_page_context_created hook the guard installs on a crawler."""
    from anveshak.scraper.fetch import install_browser_address_guard

    hooks: dict[str, _Hook] = {}

    class _Strategy:
        def set_hook(self, name: str, fn: _Hook) -> None:
            hooks[name] = fn

    class _Crawler:
        crawler_strategy = _Strategy()

    assert await install_browser_address_guard(_Crawler(), _approve) is True
    return hooks["on_page_context_created"]


def _events(logged: Any) -> list[str]:
    return [call.args[0] for call in logged.call_args_list]


async def _approve(url: str):
    from anveshak.net.url_safety import ResolvedTarget

    return ResolvedTarget(url=url, hostname="example.com", address="93.184.216.34")


async def _refuse(url: str):
    return None


class TestRouteGuard:
    async def test_an_internal_address_is_aborted(self):
        from anveshak.scraper.fetch import browser_route_guard

        route = _Route("http://ollama:11434/api/tags")
        await browser_route_guard(_refuse)(route)

        assert route.aborted is True
        assert route.continued is False

    async def test_an_external_address_continues(self):
        from anveshak.scraper.fetch import browser_route_guard

        route = _Route("https://example.com/article")
        await browser_route_guard(_approve)(route)

        assert route.continued is True
        assert route.aborted is False

    async def test_a_scheme_that_issues_no_request_continues(self):
        """data: and blob: are the page's own bytes, not an outbound request."""
        from anveshak.scraper.fetch import browser_route_guard

        guard = AsyncMock(side_effect=_refuse)
        route = _Route("data:image/png;base64,iVBORw0KGgo=")
        await browser_route_guard(guard)(route)

        assert route.continued is True
        guard.assert_not_awaited()

    async def test_one_verdict_per_host_rather_than_per_asset(self):
        from anveshak.scraper.fetch import browser_route_guard

        guard = AsyncMock(side_effect=_approve)
        handler = browser_route_guard(guard)
        for path in ("/a.js", "/b.css", "/c.png"):
            await handler(_Route(f"https://example.com{path}"))

        assert guard.await_count == 1, "a page of assets must not be a page of lookups"


class TestGuardInstallation:
    async def test_the_hook_routes_the_context(self, page_hook: _Hook) -> None:
        context = _Context()
        await page_hook(page=AsyncMock(), context=context)

        context.route.assert_awaited_once()
        context.add_init_script.assert_awaited_once()
        context.route_web_socket.assert_awaited_once()

    async def test_a_reused_context_is_guarded_once_not_once_per_page(
        self, page_hook: _Hook
    ) -> None:
        """Crawl4AI reuses one context per config and fires the hook per page.

        Registering again on every page stacks one more route handler, init
        script and websocket route on the same context for each fetch.
        """
        context = _Context()
        for _ in range(3):
            await page_hook(page=AsyncMock(), context=context)

        context.route.assert_awaited_once()
        context.add_init_script.assert_awaited_once()
        context.route_web_socket.assert_awaited_once()

    async def test_a_context_whose_route_failed_is_tried_again_on_the_next_page(
        self, page_hook: _Hook
    ) -> None:
        """Nothing else is installed on a context the route did not reach, and
        the next page installs all of it once."""
        context = _Context(route=[RuntimeError("closed"), None])
        await page_hook(page=AsyncMock(), context=context)
        context.add_init_script.assert_not_awaited()
        context.route_web_socket.assert_not_awaited()

        await page_hook(page=AsyncMock(), context=context)

        assert context.route.await_count == 2
        context.add_init_script.assert_awaited_once()
        context.route_web_socket.assert_awaited_once()

    async def test_a_part_that_failed_is_tried_again_without_restacking_the_rest(
        self, page_hook: _Hook
    ) -> None:
        """A context left with service workers or websockets unguarded on its
        first page is not left that way for the rest of its life."""
        context = _Context(
            add_init_script=[RuntimeError("closed"), None],
            route_web_socket=[RuntimeError("closed"), None],
        )
        for _ in range(3):
            await page_hook(page=AsyncMock(), context=context)

        context.route.assert_awaited_once()
        assert context.add_init_script.await_count == 2
        assert context.route_web_socket.await_count == 2

    async def test_a_crawler_with_no_hook_api_says_so(self) -> None:
        from anveshak.scraper.fetch import install_browser_address_guard

        class _Crawler:
            pass

        assert await install_browser_address_guard(_Crawler(), _approve) is False

    async def test_the_guard_can_be_turned_off_and_reports_it(self) -> None:
        from anveshak.scraper import fetch as fetch_module

        class _Crawler:
            crawler_strategy = object()

        with patch.object(fetch_module.settings, "scraper_browser_address_guard", False):
            with patch.object(fetch_module.log, "info") as logged:
                installed = await fetch_module.install_browser_address_guard(_Crawler(), _approve)

        assert installed is False
        assert logged.called, "a disabled guard must say why, not go quiet"


class TestRouteGuardSurvivesAClosingPage:
    """A page can close between the decision and the call that acts on it."""

    async def test_a_failed_continue_hands_the_route_back_to_playwright(self) -> None:
        """Playwright settles a route only when the call resolving it succeeds.

        One that raised and was swallowed leaves BrowserContext._on_route
        waiting on a future nothing will resolve, and the worker logs
        "Task was destroyed but it is pending!" when it is collected.
        fallback() settles it, and the request was approved already.
        """
        from anveshak.scraper import fetch as fetch_module

        route = _ClosedOnContinue("https://example.com/a")
        with patch.object(fetch_module.log, "debug") as logged:
            await fetch_module.browser_route_guard(_approve)(route)

        assert route.fallbacks == 1
        assert "scraper.browser_route_continue_failed" in _events(logged)

    async def test_a_failed_continue_of_an_inert_scheme_is_handed_back_too(self) -> None:
        from anveshak.scraper.fetch import browser_route_guard

        route = _ClosedOnContinue("data:image/png;base64,iVBORw0KGgo=")
        await browser_route_guard(_refuse)(route)

        assert route.fallbacks == 1

    async def test_a_failed_abort_never_falls_back_to_sending_the_request(self) -> None:
        """fallback() ends in Playwright's default continue, which would send a
        request the guard refused. A leaked task is the lesser failure, and the
        log says the asyncio error that follows is expected."""
        from anveshak.scraper import fetch as fetch_module

        route = _ClosedOnAbort("http://ollama:11434/")
        with patch.object(fetch_module.log, "info") as logged:
            await fetch_module.browser_route_guard(_refuse)(route)

        assert route.fallbacks == 0
        assert route.continued is False
        assert "scraper.browser_route_abort_failed" in _events(logged)

    async def test_a_failed_abort_of_an_unparseable_url_never_falls_back(self) -> None:
        from anveshak.scraper.fetch import browser_route_guard

        route = _ClosedOnAbort("http://[::1/")
        await browser_route_guard(_approve)(route)

        assert route.fallbacks == 0
        assert route.continued is False

    async def test_a_failed_fallback_is_logged_not_raised(self) -> None:
        from anveshak.scraper import fetch as fetch_module

        class _AlreadyHandled(_ClosedOnContinue):
            async def fallback(self) -> None:
                raise RuntimeError("Route is already handled!")

        with patch.object(fetch_module.log, "debug") as logged:
            await fetch_module.browser_route_guard(_approve)(
                _AlreadyHandled("https://example.com/a")
            )

        assert "scraper.browser_route_fallback_failed" in _events(logged)

    async def test_an_unparseable_url_is_aborted(self) -> None:
        from anveshak.scraper.fetch import browser_route_guard

        route = _Route("http://[::1/")
        await browser_route_guard(_approve)(route)

        assert route.aborted is True


class TestScraperGuards:
    """The guards the production paths actually pass to the fetch path."""

    async def test_the_proxied_guard_keeps_an_onion_url_on_onion(self):
        from anveshak.scraper.fetch import proxied_guard

        target = await proxied_guard("http://abcdefgh.onion/page")

        assert target is not None
        assert target.address is None, "the proxy resolves it, so nothing is pinned here"

    async def test_the_proxied_guard_refuses_an_internal_name(self):
        from anveshak.scraper.fetch import proxied_guard

        assert await proxied_guard("http://localhost:5432/") is None

    async def test_the_proxied_guard_refuses_an_unparseable_url(self):
        from anveshak.scraper.fetch import proxied_guard

        assert await proxied_guard("http://[::1/") is None

    async def test_the_proxied_guard_resolves_nothing(self, monkeypatch):
        """Resolving a name we will not connect to is a question for the proxy."""
        from anveshak.net import url_safety
        from anveshak.scraper.fetch import proxied_guard

        async def _fail(hostname: str) -> list[str]:
            raise AssertionError("the proxied guard must not resolve a name")

        monkeypatch.setattr(url_safety, "_resolve_host", _fail)

        assert await proxied_guard("https://outlet.example.in/a") is not None

    async def test_guard_for_picks_the_resolving_guard_without_a_proxy(self):
        from anveshak.net.url_safety import resolve_external_target
        from anveshak.scraper.fetch import guard_for, proxied_guard

        assert guard_for(None) is resolve_external_target
        assert guard_for("socks5://tor-proxy:9050") is proxied_guard

    async def test_a_degradation_is_reported_once_not_once_per_request(self):
        from anveshak.scraper import fetch as fetch_module

        fetch_module._degradations_logged.clear()
        try:
            with patch.object(fetch_module.log, "info") as logged:
                for _ in range(3):
                    await fetch_module.proxied_guard("https://outlet.example.in/a")

            assert logged.call_count == 1
        finally:
            fetch_module._degradations_logged.clear()


class TestOnionNamesAreNeverResolved:
    """A clearnet resolver must never be asked about a hidden service."""

    async def test_the_resolving_guard_refuses_an_onion_name(self, monkeypatch):
        from anveshak.net import url_safety

        async def _fail(hostname: str) -> list[str]:
            raise AssertionError("an onion name reached the resolver")

        monkeypatch.setattr(url_safety, "_resolve_host", _fail)

        assert await url_safety.resolve_external_target("http://abcdefgh.onion/x") is None
