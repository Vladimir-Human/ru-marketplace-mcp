"""Opt-in, disposable Playwright Chromium provider for public GET/DOM reads."""
# START_MODULE_CONTRACT
# PURPOSE: Run an existing connector extractor inside an owned, non-persistent browser context.
# SCOPE: No remote connection, persistent directory, inherited browser state, credential API or retry.
# DEPENDS: M-BROWSER-PROVIDER; M-CHROME-CDP and optional Playwright lazily; M-NAV-GUARD; M-URL-POLICY;
#          M-ERRORS; M-CHALLENGE; M-LOGGING; stdlib asyncio, contextlib, importlib, typing, urllib.parse.
# LINKS: M-PLAYWRIGHT-PROVIDER; R-BROWSER-PROVIDER; R-READ-ONLY; R-CDP-REDIRECT-GUARD; R-CDP-NAV-TIMEOUT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _ReadPage: Expose only the pre-existing connector page protocol with before/after URL checks.
# _navigate: Require the browser-side redirect guard, check the response before waiting for DOM.
# PlaywrightProvider: Local readiness and bounded, cancellation-safe context ownership.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from importlib.util import find_spec
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from mcp_core.challenge import detect_challenge_html, detect_challenge_url, detect_rate_limit_html
from mcp_core.errors import ChallengeRequiredError, TransportDownError
from mcp_core.logging import log_event
from mcp_core.sources import BY_NAME
from mcp_core.transport import nav_guard
from mcp_core.transport.browser_provider import (
    PUBLIC_READ,
    BrowserRequest,
    Capability,
    ProviderStatus,
    browser_requirements,
    restrict_hosts,
    source_for_policy,
)
from mcp_core.url_policy import url_on_hosts

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext, Page, Response, Route


def _public_url(url: str, hosts: frozenset[str]) -> bool:
    return url.startswith("https://") and url_on_hosts(url, hosts) and urlsplit(url).port in (None, 443)


def _guard(url: str, hosts: frozenset[str]) -> None:
    if not _public_url(url, hosts):
        from mcp_core.transport.chrome_cdp import NavigationPolicyError

        raise NavigationPolicyError(url, hosts)


class _ReadPage:
    """Internal connector seam only. Never hand the browser/context to the host bridge."""

    def __init__(self, page: Page, hosts: frozenset[str]) -> None:
        self._page = page
        self._hosts = hosts

    @property
    def url(self) -> str:
        return self._page.url

    async def evaluate(self, expression: str, arg: object = None) -> Any:
        _guard(self.url, self._hosts)
        value = await self._page.evaluate(expression, arg)
        _guard(self.url, self._hosts)
        return value


async def _close(close: Callable[[], Awaitable[None]]) -> None:
    try:
        async with asyncio.timeout(3):
            await close()
    except Exception:
        # The enclosing browser and driver are independently owned and still close.
        log_event("browser.playwright.cleanup_failed")


async def _navigate(ctx: BrowserContext, page: Page, request: BrowserRequest, stack: AsyncExitStack) -> None:
    from mcp_core.transport import chrome_cdp as cdp

    hosts = request.allowed_hosts
    blocked = False
    refused: tuple[int, str] | None = None

    def observe(response: Response) -> None:
        # CDP may wait for the original tab to reload on 401/403. A new isolated
        # reader must stop on that first answer, including an empty response.
        nonlocal refused
        if (
            response.status in cdp._ANTIBOT_RECHECK_STATUSES
            and response.frame == page.main_frame
            and response.request.is_navigation_request()
        ):
            refused = (response.status, response.url)

    async def constrain(route: Route) -> None:
        nonlocal blocked
        req = route.request
        if req.method not in {"GET", "HEAD"} or not _public_url(req.url, hosts):
            if req.is_navigation_request():
                blocked = True
            await route.abort()
        else:
            await route.continue_()

    # Playwright routes alone can miss redirect hops. Require the same browser-side
    # request-stage guard as CDP and retain it for the entire read.
    async with asyncio.timeout(request.navigation_timeout_ms / 1000):
        await ctx.route("**/*", constrain)
        guard = await stack.enter_async_context(nav_guard.playwright_guard(ctx, page, allowed_hosts=hosts))
        if not guard.enabled:
            raise TransportDownError("Playwright navigation guard unavailable", provider=request.source)
        page.on("response", observe)
        try:
            # Empty 429 documents can fail goto with ERR_HTTP_RESPONSE_CODE_FAILURE.
            # Reuse the CDP main-frame response observer so that refusal wins the race.
            response = await cdp._goto_playwright(
                page,
                request.url,
                wait_until="commit",
                timeout_ms=request.navigation_timeout_ms,
                wait_for_dom_parsed=True,
            )
        except Exception:
            if blocked or guard.blocked:
                raise cdp.NavigationPolicyError("", hosts) from None
            if refused is not None:
                raise cdp.NavBlocked(*refused) from None
            raise
        finally:
            page.remove_listener("response", observe)
        _guard(page.url, hosts)
        if response is None or response.status >= 400:
            raise cdp.NavBlocked(response.status if response else None, page.url)
        if request.wait_for_dom_parsed:
            await page.wait_for_function(cdp._DOM_PARSED_JS, timeout=request.navigation_timeout_ms)
        else:
            await page.wait_for_load_state("domcontentloaded", timeout=request.navigation_timeout_ms)
    async with asyncio.timeout(request.wait_ms / 1000 + 5):
        if request.wait_ms:
            await page.wait_for_timeout(request.wait_ms)
        _guard(page.url, hosts)
        if guard.blocked or blocked:
            raise cdp.NavigationPolicyError("", hosts)
        snippet = await page.evaluate("() => document.documentElement.outerHTML.slice(0, 32768)")
        if detect_rate_limit_html(snippet):
            raise cdp.NavBlocked(429, page.url)
        if challenge := detect_challenge_url(page.url) or detect_challenge_html(snippet, url=page.url):
            raise ChallengeRequiredError(
                "The isolated browser encountered a human check.",
                provider=request.source,
                challenge_type=challenge.challenge_type,
                user_action="Ask the user to review the site manually. No browser tab was retained.",
            )


class PlaywrightProvider:
    name = "playwright"
    capabilities = PUBLIC_READ | {Capability.JAVASCRIPT, Capability.SAME_ORIGIN_FETCH, Capability.ISOLATED_CONTEXT}

    @staticmethod
    def _executable() -> str | None:
        if find_spec("playwright") is None:
            return None
        from mcp_core.transport.chrome_cdp import _find_chrome

        return _find_chrome()

    def status(self, source: str) -> ProviderStatus:
        return ProviderStatus(self.name, self.capabilities, "unverified" if self._executable() else "unavailable")

    @asynccontextmanager
    async def open_page(self, request: BrowserRequest) -> AsyncIterator[_ReadPage]:
        """A new temporary browser, context and page for this read; never attach to an existing profile."""
        _guard(request.url, request.allowed_hosts)
        if not request.source or request.source != source_for_policy(request.allowed_hosts):
            raise TransportDownError("Playwright requires registered source hosts")
        needs = browser_requirements(request.source, env=os.environ, live_page=True)
        if (
            not needs
            or not needs <= self.capabilities
            or request.ozon_windows_compat
            or request.allowed_hosts != restrict_hosts(request.allowed_hosts, BY_NAME[request.source].page_hosts)
        ):
            raise TransportDownError("Playwright does not support this source policy", provider=request.source)
        from mcp_core.transport.chrome_cdp import _navigation_timeout_ms

        _navigation_timeout_ms(request.navigation_timeout_ms)
        if type(request.wait_ms) is not int or not 0 <= request.wait_ms <= 60_000:
            raise ValueError("Invalid Playwright settle delay")
        executable = self._executable()
        if not executable:
            raise TransportDownError("Local Playwright Chromium unavailable", provider=request.source)
        from playwright.async_api import Error as PlaywrightError
        from playwright.async_api import TimeoutError as PlaywrightTimeout
        from playwright.async_api import async_playwright

        async with AsyncExitStack() as owned:
            try:
                async with asyncio.timeout(25):
                    driver = await async_playwright().start()
                    owned.push_async_callback(_close, driver.stop)
                    browser = await driver.chromium.launch(
                        headless=True,
                        chromium_sandbox=True,
                        executable_path=executable,
                        timeout=20_000,
                    )
                    owned.push_async_callback(_close, browser.close)
                    ctx = await browser.new_context(accept_downloads=False, service_workers="block")
                    owned.push_async_callback(_close, ctx.close)
                    page = await ctx.new_page()
                await _navigate(ctx, page, request, owned)
            except (TimeoutError, PlaywrightTimeout):
                raise TimeoutError("Isolated Playwright browser timed out") from None
            except PlaywrightError:
                raise TransportDownError("Isolated Playwright browser failed", provider=request.source) from None
            yield _ReadPage(page, request.allowed_hosts)
