"""Source-aware dispatch for the connector-owned navigation and render seams.

``PreparedPage.enter`` runs *inside* open_page’s existing permit. A semantic
host read replaces that whole navigation, so takes its own permit. A fallback
is selected from metadata only; there is no retry loop around either operation.
"""
# START_MODULE_CONTRACT
# PURPOSE: Select one compatible direct browser or one authorized public snapshot provider.
# SCOPE: Task-scoped registration and environment policy, redacted diagnostics and guarded dispatch.
# DEPENDS: M-BROWSER-PROVIDER; M-PLAYWRIGHT-PROVIDER; M-BROWSER-BRIDGE; M-CHROME-CDP lazily;
#          M-BROWSER-LIFECYCLE; M-TRACING; M-SOURCES; M-ERRORS; M-LOGGING; M-URL-POLICY; M-REDACT; stdlib.
# LINKS: M-PROVIDERS; R-BROWSER-PROVIDER; R-BROWSER-BRIDGE; R-NAV-HOSTS; R-TRANSPORT; R-CDP-NAV-TIMEOUT; R-MANAGED-LIFECYCLE.shutdown; R-TRACING.stages.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# ChromeCDPProvider: Preserve the existing guarded CDP attach and its raw handshake fallback.
# use_browser_provider: Bind a trusted adapter only for a scoped task tree.
# catalog_cache_route: Separate public reads by active grant and never let a cached answer bypass selection.
# _plan: Match each permitted adapter to its own operation before diagnostics or dispatch.
# browser_diagnostics: Compare preferences with connector-owned routes and inspect capabilities offline.
# prepare_ozon_open_card: Require native selection before reading existing loopback tabs without navigation.
# prepare_provider_page, PreparedPage: Choose once before taking the provider-specific lease or queuing.
# enter_provider_page: Direct dispatch on the caller’s exit stack inside its CDP navigation budget.
# open_provider_page: Context manager when a caller owns no exit stack.
# read_public_snapshot: Check the scoped grant before the read and again before accepting a projection.
# END_MODULE_MAP

from __future__ import annotations

import math
import os
from collections.abc import AsyncIterator, Collection, Hashable, Iterator, Mapping
from contextlib import (
    AbstractAsyncContextManager,
    AbstractContextManager,
    AsyncExitStack,
    asynccontextmanager,
    contextmanager,
    nullcontext,
)
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from importlib.util import find_spec
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from mcp_core.errors import PermissionDeniedError, RateLimitedError, TransportDownError
from mcp_core.logging import log_event
from mcp_core.redact import redact_error_text
from mcp_core.sources import BY_NAME, source_route
from mcp_core.tracing import span
from mcp_core.transport.browser_bridge import AgentBrowserBridge, public_operation
from mcp_core.transport.browser_provider import (
    BRIDGE_CAPABILITIES,
    BROWSER_NAME,
    PUBLIC_READ,
    SNAPSHOT_SOURCES,
    BrowserPolicy,
    BrowserProvider,
    BrowserRequest,
    BrowserStrategy,
    Capability,
    ProviderStatus,
    Selection,
    browser_requirements,
    restrict_hosts,
    select_provider,
    source_for_policy,
)
from mcp_core.transport.playwright_provider import PlaywrightProvider
from mcp_core.url_policy import url_on_hosts

if TYPE_CHECKING:
    from mcp_core.transport.chrome_cdp import PageLike


class ChromeCDPProvider:
    """Same operator-owned local or remote endpoint; no new addressing or authorization mode."""

    name = "chrome_cdp"
    capabilities = PUBLIC_READ | {
        Capability.JAVASCRIPT,
        Capability.SAME_ORIGIN_FETCH,
        Capability.REGISTERED_API_FETCH,
        Capability.QUERY_POST,
        Capability.OWNED_POPUP,
        Capability.SCREENSHOT,
        Capability.PERSISTENT_SESSION,
        Capability.MANUAL_HANDOFF,
        Capability.NATIVE_FALLBACK,
    }

    def __init__(self, available: bool | None = None) -> None:
        self._available = available

    def status(self, source: str) -> ProviderStatus:
        if self._available is False or find_spec("playwright") is None:
            return ProviderStatus(self.name, self.capabilities, "unavailable")
        return ProviderStatus(self.name, self.capabilities, "ready" if self._available else "unverified")

    @asynccontextmanager
    async def open_page(self, request: BrowserRequest) -> AsyncIterator[PageLike]:
        async with AsyncExitStack() as stack:
            yield await self.enter_page(stack, request)

    async def enter_page(self, stack: AsyncExitStack, request: BrowserRequest) -> PageLike:
        """The owner must settle its permit before unwinding an off-host target."""
        from mcp_core.transport import chrome_cdp as cdp

        cdp._check_final_host(request.url, request.allowed_hosts)
        options: dict[str, Any] = {
            "navigation_timeout_ms": cdp._navigation_timeout_ms(request.navigation_timeout_ms),
            "allowed_hosts": request.allowed_hosts,
        }
        if request.wait_for_dom_parsed:
            options["wait_for_dom_parsed"] = True
        if request.ozon_windows_compat:
            cdp._validate_ozon_compat_url(request.url)
            options["ozon_windows_compat"] = True
        # Catch only failure to enter the CDP context, never exceptions from a yielded page.
        page: PageLike
        try:
            page = await stack.enter_async_context(cdp._playwright_page(request.url, request.wait_ms, **options))
        except cdp._CdpConnectTimeout as attach_exc:
            try:
                page = await stack.enter_async_context(cdp._raw_cdp_page(request.url, request.wait_ms, **options))
            except (cdp.NavBlocked, cdp.NavigationPolicyError):
                raise
            except Exception as raw_exc:
                detail = redact_error_text(str(raw_exc), max_len=160)
                raise TransportDownError(
                    f"{attach_exc} The raw-CDP fallback failed too: {type(raw_exc).__name__}: {detail}"
                ) from raw_exc
        cdp._check_final_host(page.url, request.allowed_hosts)
        if request.ozon_windows_compat:
            try:
                cdp._validate_ozon_compat_url(page.url)
            except ValueError as exc:
                raise cdp.NavigationPolicyError(page.url, cdp._OZON_COMPAT_HOSTS) from exc
        return page


# START_BLOCK_SCOPED_PROVIDERS
_Adapter = BrowserProvider | AgentBrowserBridge


@dataclass
class _Binding:
    adapter: _Adapter
    active: bool = True
    cache_scope: object = field(default_factory=object)


_BOUND: ContextVar[tuple[_Binding, ...]] = ContextVar("marketplace_browser_providers", default=())
_NATIVE_ONLY = {Capability.NATIVE_FALLBACK, Capability.PERSISTENT_SESSION, Capability.OWNED_POPUP}


def _bound(provider: _Adapter) -> bool:
    return any(entry.active and entry.adapter is provider for entry in _BOUND.get())


@contextmanager
def use_browser_provider(provider: _Adapter) -> Iterator[None]:
    """Trusted application setup only: configuration selects names, never code or endpoints."""
    name = provider.name
    if (
        not BROWSER_NAME.fullmatch(name)
        or name in {"chrome_cdp", "playwright"}
        or (name in {"agent", "dsh"} and not isinstance(provider, AgentBrowserBridge))
        or any(binding.active and binding.adapter.name == name for binding in _BOUND.get())
    ):
        raise ValueError("Invalid or duplicate browser adapter")
    binding = _Binding(provider)
    token = _BOUND.set((*_BOUND.get(), binding))
    try:
        yield
    finally:
        # Child tasks can outlive a ContextVar reset. Revoke their inherited binding too.
        binding.active = False
        _BOUND.reset(token)


# END_BLOCK_SCOPED_PROVIDERS


@dataclass(frozen=True)
class _Plan:
    policy: BrowserPolicy
    required: frozenset[Capability]
    statuses: dict[str, ProviderStatus]
    selection: Selection
    adapter: _Adapter | None = None

    def validate_fallback(self, source: str | None, url: str) -> None:
        # A missing anonymous reader is never consent to open an account or profile page.
        if source in SNAPSHOT_SOURCES and self.selection.reason and self.policy.providers[0] in {"agent", "dsh"}:
            public_operation(source, url)

    def require(self, source: str) -> _Adapter:
        if self.selection.reason == "disabled":
            raise PermissionDeniedError("Browser access was not granted for this source")
        if self.adapter is None:
            missing = ", ".join(sorted(self.selection.missing))
            detail = f"; missing {missing}" if missing else ""
            primary = f" ({self.policy.providers[0]})" if self.statuses else ""
            raise TransportDownError(
                f"No compatible browser{primary}: {self.selection.reason}{detail}", provider=source or None
            )
        log_event(
            "browser.provider.selected",
            source=source or None,
            provider=self.adapter.name,
            fallback_reason=self.selection.reason,
        )
        return self.adapter


def _plan(source: str, env: Mapping[str, str], *, live_page: bool = False, cdp_available: bool | None = None) -> _Plan:
    required = browser_requirements(source, env=env, live_page=live_page)
    if not required and not live_page:
        # HTTP-only sources neither need a browser provider nor depend on its registration.
        return _Plan(BrowserPolicy(), required, {}, Selection(None, "http_only"))
    adapters: dict[str, _Adapter] = {"chrome_cdp": ChromeCDPProvider(cdp_available), "playwright": PlaywrightProvider()}
    adapters.update({entry.adapter.name: entry.adapter for entry in _BOUND.get() if entry.active})
    try:
        policy = BrowserPolicy.from_env(source, env)
        if not set(policy.providers) <= adapters.keys() | {"dsh", "agent"}:
            raise ValueError("Unknown provider")
    except ValueError:
        return _Plan(BrowserPolicy(), required, {}, Selection(None, "invalid_configuration"))
    if not required:
        # Preserve internal CDP utilities with their own explicit, non-registry policy.
        if policy.providers[0] != "chrome_cdp":
            return _Plan(policy, required, {}, Selection(None, "unsupported_source"))
        required = PUBLIC_READ | {Capability.NATIVE_FALLBACK}
    statuses: dict[str, ProviderStatus] = {}
    requirements = dict.fromkeys(policy.providers, required)
    for name in policy.providers:
        adapter = adapters.get(name)
        if source in SNAPSHOT_SOURCES and not live_page:
            # Only a projection replaces the extractor. A direct page still has to run it.
            projection = isinstance(adapter, AgentBrowserBridge) or name in {"agent", "dsh"}
            requirements[name] = required | (BRIDGE_CAPABILITIES if projection else {Capability.JAVASCRIPT})
        if adapter is None:
            statuses[name] = ProviderStatus(name, frozenset(), "unavailable")
            continue
        try:
            status = adapter.status(source)
            if not isinstance(status, ProviderStatus) or status.name != name:
                raise ValueError("Mismatched provider identity")
            if not isinstance(adapter, (ChromeCDPProvider, AgentBrowserBridge)):
                status = replace(status, capabilities=status.capabilities - _NATIVE_ONLY)
                if not callable(getattr(adapter, "open_page", None)):
                    status = ProviderStatus(name, frozenset(), "unavailable")
            statuses[name] = status
        except Exception:
            statuses[name] = ProviderStatus(name, frozenset(), "failed")
    selection = select_provider(policy, statuses, requirements)
    selected = selection.provider
    required = requirements[selected.name if selected else policy.providers[0]]
    return _Plan(policy, required, statuses, selection, adapters[selected.name] if selected else None)


def catalog_cache_route(source: str, url: str) -> tuple[Hashable | None, bool]:
    """Select a cache namespace without keeping a reader or its grant alive."""
    plan = _plan(source, os.environ)
    adapter = plan.adapter
    if adapter is None:
        return None, False  # Never answer from cache instead of dispatching a refusal.
    plan.validate_fallback(source, url)
    projected = isinstance(adapter, AgentBrowserBridge)
    if projected:
        public_operation(source, url)
    if isinstance(adapter, ChromeCDPProvider):
        return url, False
    if isinstance(adapter, PlaywrightProvider):
        return (adapter.name, url), False
    for entry in _BOUND.get():
        if entry.active and entry.adapter is adapter:
            return (entry.cache_scope, url), projected
    return None, projected


def _route_diagnostics(source: str, route: str, plan: _Plan, env: Mapping[str, str]) -> dict[str, Any]:
    """Describe web tiers, not cache hits, optional official APIs or an observed request.

    The connector owns HTTP and can already have read it when it asks for a browser.
    Provider selection cannot impose a different tier order or add a fallback.
    """
    http = route not in {"cdp", "dom"}
    browser = plan.selection.provider is not None
    policy = plan.policy
    invalid_strategy = False
    if plan.selection.reason in {"invalid_configuration", "http_only"}:
        # A skipped or rejected provider list must not erase a valid preference.
        try:
            policy = BrowserPolicy(strategy=BrowserStrategy.from_env(source, env))
        except ValueError:
            invalid_strategy = True
    prefers_browser = policy.strategy in {BrowserStrategy.BROWSER_FIRST, BrowserStrategy.BROWSER_ONLY}
    # Avito search and Lamoda cards start with HTTP, their other tools with CDP.
    # Yandex Eda search is HTTP and cards use CDP; they are not fallback tiers.
    # A selected Ozon card has its own path or fails validation before reading.
    mixed = source in {"avito", "lamoda", "yandex_eda"} or (source == "ozon" and "OZON_OPEN_CARD_SKU" in env)
    effective = (["http"] if http else []) + (["browser"] if browser else [])
    status, reason = "compatible", None
    if route == "api":
        status, reason = "not_applicable", "http_only"
    elif invalid_strategy:
        status, reason = "invalid_configuration", "invalid_configuration"
    elif mixed:
        status, reason = ("incompatible" if prefers_browser else "compatible"), "operation_dependent"
    elif http and prefers_browser:
        status, reason = "incompatible", "fixed_http_first"
    return {
        "strategy": policy.strategy.value,
        "route_order": list(policy.route_order(http=http, browser=browser)),
        "effective_route_order": None if mixed else effective,
        "strategy_status": status,
        "strategy_reason": reason,
    }


def browser_diagnostics(
    source: str, *, env: Mapping[str, str] | None = None, cdp_available: bool | None = None
) -> dict[str, Any]:
    """Metadata only; the caller can supply its existing CDP probe. Never starts a browser."""
    settings = os.environ if env is None else env
    if source not in BY_NAME or BY_NAME[source].kind != "marketplace":
        raise ValueError("Unknown browser source")
    plan = _plan(source, settings, cdp_available=cdp_available)
    selection, policy = plan.selection, plan.policy
    chosen = selection.provider
    route = source_route(source, env=settings)
    return {
        "source": source,
        "source_route": route,
        "requires_login": BY_NAME[source].requires_login,
        **_route_diagnostics(source, route, plan, settings),
        "requested_provider": policy.providers[0] if plan.statuses else None,
        "provider": chosen.name if chosen else None,
        "available": chosen.available if chosen else False,
        "active_session": chosen.active_session if chosen else None,
        "capabilities": sorted(chosen.capabilities) if chosen else [],
        "required_capabilities": sorted(plan.required),
        "missing_capabilities": sorted(selection.missing),
        "fallback_reason": selection.reason if chosen else None,
        "reason": None if chosen else selection.reason,
        "providers": {
            name: {
                "status": info.status,
                "available": info.available,
                "capabilities": sorted(info.capabilities),
                "active_session": info.active_session,
            }
            for name, info in plan.statuses.items()
        },
    }


def _fallback(reason: str | None) -> AbstractContextManager[object]:
    if reason is None:
        return nullcontext()
    return span("fallback", fallback="unsupported" if reason == "incompatible" else "unavailable")


def prepare_ozon_open_card() -> AbstractAsyncContextManager[Collection[PageLike]]:
    """Select before attach; only the connector validates the opt-in and matches the selected SKU."""
    from mcp_core.transport import chrome_cdp as cdp

    plan = _plan("ozon", os.environ)
    if not isinstance(plan.require("ozon"), ChromeCDPProvider) or not cdp.CDP_IS_LOOPBACK:
        raise TransportDownError("Open card requires the existing loopback Chrome", provider="ozon")

    @asynccontextmanager
    async def existing_pages() -> AsyncIterator[Collection[PageLike]]:
        # Neither get_browser (autostart) nor open_page (navigation) is allowed here.
        with _fallback(plan.selection.reason):
            async with cdp._attach_browser() as browser:
                yield browser.contexts[0].pages

    return existing_pages()


@dataclass(frozen=True)
class PreparedPage:
    """A single preflight decision, pinned while a navigation waits for its permit."""

    request: BrowserRequest
    adapter: BrowserProvider
    fallback_reason: str | None

    def lease(self) -> AbstractContextManager[None]:
        # Only a managed Chrome operation may read or update that profile’s lease directory.
        if isinstance(self.adapter, ChromeCDPProvider):
            from mcp_core.transport.lifecycle import browser_operation

            return browser_operation()
        return nullcontext()

    async def enter(self, stack: AsyncExitStack) -> PageLike:
        from mcp_core.transport import chrome_cdp as cdp

        with _fallback(self.fallback_reason):
            if isinstance(self.adapter, ChromeCDPProvider):
                return await self.adapter.enter_page(stack, self.request)
            if not isinstance(self.adapter, PlaywrightProvider) and not _bound(self.adapter):
                raise PermissionDeniedError("Browser grant ended while queued")
            with span("browser.navigate", source=self.request.source) as navigation:
                try:
                    page = await stack.enter_async_context(self.adapter.open_page(self.request))
                except cdp.NavBlocked as exc:
                    if exc.status is not None:
                        navigation.http_status(exc.status)
                    raise
                hosts = self.request.allowed_hosts
                cdp._check_final_host(page.url, hosts)
                if not page.url.startswith("https://") or urlsplit(page.url).port not in (None, 443):
                    raise cdp.NavigationPolicyError(page.url, hosts)
                return page


# START_CONTRACT: prepare_provider_page
# PURPOSE: Select a trusted page adapter before taking a managed-browser lease or contacting the site.
# INPUTS: Connector URL, explicit source hosts and CDP-compatible navigation options.
# OUTPUTS: One validated navigation. The caller owns its lease, permit and cleanup stack.
# SIDE_EFFECTS: Local capability checks only. Never changes provider after navigation.
# END_CONTRACT: prepare_provider_page
def prepare_provider_page(
    url: str,
    wait_ms: int = 5000,
    *,
    allowed_hosts: Collection[str] | None,
    navigation_timeout_ms: float | None = None,
    ozon_windows_compat: bool = False,
    wait_for_dom_parsed: bool = False,
) -> PreparedPage:
    from mcp_core.transport import chrome_cdp as cdp

    hosts = frozenset(allowed_hosts or ())
    cdp._check_final_host(url, hosts)
    timeout = cdp._navigation_timeout_ms(navigation_timeout_ms)
    source = source_for_policy(hosts)
    plan = _plan(source or "", os.environ, live_page=True)
    plan.validate_fallback(source, url)
    provider = plan.require(source or "")
    if isinstance(provider, AgentBrowserBridge):
        raise TransportDownError("Browser host cannot execute connector scripts")
    if ozon_windows_compat:
        cdp._validate_ozon_compat_url(url)
    if not isinstance(provider, ChromeCDPProvider):
        if not source or ozon_windows_compat or Capability.NATIVE_FALLBACK in plan.required:
            raise TransportDownError("This route requires the existing CDP transport")
        # Restrict a connector that supplied its full fetch policy to registered page hosts.
        hosts = restrict_hosts(hosts, BY_NAME[source].page_hosts)
        cdp._check_final_host(url, hosts)
        if not url.startswith("https://") or urlsplit(url).port not in (None, 443):
            raise cdp.NavigationPolicyError(url, hosts)
    request = BrowserRequest(source, url, hosts, timeout, wait_ms, wait_for_dom_parsed, ozon_windows_compat)
    return PreparedPage(request, provider, plan.selection.reason)


async def enter_provider_page(
    stack: AsyncExitStack,
    url: str,
    wait_ms: int = 5000,
    *,
    allowed_hosts: Collection[str] | None,
    navigation_timeout_ms: float | None = None,
    ozon_windows_compat: bool = False,
    wait_for_dom_parsed: bool = False,
) -> PageLike:
    """Lower-level entry for callers already holding a navigation permit."""
    prepared = prepare_provider_page(
        url,
        wait_ms,
        allowed_hosts=allowed_hosts,
        navigation_timeout_ms=navigation_timeout_ms,
        ozon_windows_compat=ozon_windows_compat,
        wait_for_dom_parsed=wait_for_dom_parsed,
    )
    stack.enter_context(prepared.lease())
    return await prepared.enter(stack)


@asynccontextmanager
async def open_provider_page(
    url: str,
    wait_ms: int = 5000,
    *,
    allowed_hosts: Collection[str] | None,
    navigation_timeout_ms: float | None = None,
    ozon_windows_compat: bool = False,
    wait_for_dom_parsed: bool = False,
) -> AsyncIterator[PageLike]:
    """Use the same permit, lease, origin checks and exit stack as the connector entry point."""
    from mcp_core.transport.chrome_cdp import open_page

    async with open_page(
        url,
        wait_ms,
        allowed_hosts=allowed_hosts,
        navigation_timeout_ms=navigation_timeout_ms,
        ozon_windows_compat=ozon_windows_compat,
        wait_for_dom_parsed=wait_for_dom_parsed,
    ) as page:
        yield page


# START_CONTRACT: read_public_snapshot
# PURPOSE: Substitute a strictly authorized semantic snapshot for one compatible connector extraction.
# INPUTS: No extractor, credentials, browser address or session id. The connector already paced this read.
# OUTPUTS: Checked JSON under the original grant, or None only when no bridge call was made. Failure is always terminal.
# SIDE_EFFECTS: A single cancellation-aware host read, charged to the shared navigation budget.
# END_CONTRACT: read_public_snapshot
async def read_public_snapshot(
    url: str,
    wait_ms: int,
    *,
    allowed_hosts: Collection[str],
    max_body_bytes: int,
    evaluate_timeout: float = 30.0,
    wait_for_dom_parsed: bool = False,
) -> str | None:
    hosts = frozenset(allowed_hosts)
    source = source_for_policy(hosts)
    if not source or source not in SNAPSHOT_SOURCES:
        return None
    plan = _plan(source, os.environ)
    if plan.adapter is not None and not isinstance(plan.adapter, AgentBrowserBridge):
        plan.validate_fallback(source, url)
        return None
    provider = plan.require(source)
    if not isinstance(provider, AgentBrowserBridge):
        raise TransportDownError("Not a public browser reader")
    from mcp_core.transport import chrome_cdp as cdp

    if not url_on_hosts(url, hosts) or not url_on_hosts(url, BY_NAME[source].page_hosts):
        raise PermissionDeniedError("Browser host does not accept this page")
    if isinstance(evaluate_timeout, bool) or not math.isfinite(evaluate_timeout) or evaluate_timeout <= 0:
        raise ValueError("Invalid snapshot deadline")
    # The host must return the completed DOM projection even when the native
    # connector did not need to opt into the earlier DOM-parsed wait.
    timeout_ms = min(cdp._navigation_timeout_ms(None), evaluate_timeout * 1000)
    host = urlsplit(url).hostname or ""
    permit = await cdp._acquire_navigation_permit(host)
    try:
        if not _bound(provider):
            raise PermissionDeniedError("Public browser grant ended while queued")
        with _fallback(plan.selection.reason), span("browser.session", source=source):
            result = await provider.read_public_page(
                source, url, wait_ms=wait_ms, timeout_ms=timeout_ms, max_body_bytes=max_body_bytes
            )
            # A child task can outlive its grant. A discarded success must not clear
            # a concurrent cooldown; real refusals and cancellation keep their own paths.
            if not _bound(provider) or provider.status(source).status == "disabled":
                raise PermissionDeniedError("Public browser grant ended during the read")
        permit.ok()
        return result
    except RateLimitedError as exc:
        permit.refused(429)
        if exc.retry_after_s:
            cdp.navigation_budget().record_cooldown(host, exc.retry_after_s)
        raise
    except BaseException:
        permit.neutral()
        raise
    finally:
        permit.release()
