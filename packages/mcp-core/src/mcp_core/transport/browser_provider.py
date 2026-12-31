"""Pure browser provider contract. Only trusted, in-process adapters own live pages."""
# START_MODULE_CONTRACT
# PURPOSE: Negotiate the capabilities of a source before a provider receives a request.
# SCOPE: Source metadata, static policy and preflight only. No network, SDK import or plugin loading.
# DEPENDS: M-SOURCES; stdlib dataclasses, enum, collections.abc, contextlib, re, typing.
# LINKS: M-BROWSER-PROVIDER; M-PROVIDERS; R-BROWSER-PROVIDER; R-CDP-CAPABILITY-TRUTH; R-INPUT-TRUST.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# Capability: Vocabulary shared by trusted adapters, constrained readers and diagnostics.
# BrowserRequest, BrowserProvider: Validated navigation inputs and the trusted adapter protocol.
# BrowserPolicy: One canonical source’s effective environment settings.
# source_for_policy, browser_requirements: Resolve an explicit source policy and its required operations.
# select_provider: Ordered, finite, pre-navigation selection; never retries a read.
# END_MODULE_MAP

from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Literal, Protocol

from mcp_core.sources import BY_NAME, SOURCES, source_route

if TYPE_CHECKING:
    from mcp_core.transport.chrome_cdp import PageLike


class Capability(StrEnum):
    NAVIGATE = "navigate"
    WAIT_FOR_DOM = "wait_for_dom"
    DOM_SNAPSHOT = "dom_snapshot"
    JAVASCRIPT = "javascript"  # Existing connector extractors, not a host or MCP operation.
    SAME_ORIGIN_FETCH = "same_origin_fetch"
    REGISTERED_API_FETCH = "registered_api_fetch"
    QUERY_POST = "query_post"
    OWNED_POPUP = "owned_popup"
    SCREENSHOT = "screenshot"
    NETWORK_EVENTS = "network_events"
    PERSISTENT_SESSION = "persistent_session"
    MANUAL_HANDOFF = "manual_handoff"
    ISOLATED_CONTEXT = "isolated_context"
    NATIVE_FALLBACK = "native_fallback"  # Existing hybrid connectors keep their CDP path only.


PUBLIC_READ = frozenset({Capability.NAVIGATE, Capability.WAIT_FOR_DOM, Capability.DOM_SNAPSHOT})
BRIDGE_CAPABILITIES = PUBLIC_READ | {Capability.ISOLATED_CONTEXT, Capability.MANUAL_HANDOFF}
BROWSER_NAME = re.compile(r"[a-z][a-z0-9_]{0,31}")


@dataclass(frozen=True)
class BrowserRequest:
    source: str | None
    url: str
    allowed_hosts: frozenset[str]
    navigation_timeout_ms: float
    wait_ms: int
    wait_for_dom_parsed: bool = False
    ozon_windows_compat: bool = False


@dataclass(frozen=True)
class ProviderStatus:
    """No arbitrary diagnostic text; unverified means no live availability claim."""

    name: str
    capabilities: frozenset[Capability]
    status: Literal["ready", "unverified", "unavailable", "incompatible", "disabled", "failed"] = "ready"
    active_session: bool | None = None

    def __post_init__(self) -> None:
        if (
            not BROWSER_NAME.fullmatch(self.name)
            or self.status not in {"ready", "unverified", "unavailable", "incompatible", "disabled", "failed"}
            or (self.active_session is not None and not isinstance(self.active_session, bool))
        ):
            raise ValueError("Invalid browser diagnostics")
        object.__setattr__(self, "capabilities", frozenset(Capability(item) for item in self.capabilities))

    @property
    def available(self) -> bool | None:
        return None if self.status == "unverified" else self.status == "ready"


class BrowserProvider(Protocol):
    """Trusted local SDK adapter. A host bridge never implements this live-page surface."""

    @property
    def name(self) -> str: ...

    def status(self, source: str) -> ProviderStatus:
        """Read local capability metadata without acquiring or navigating a browser."""
        ...

    def open_page(self, request: BrowserRequest) -> AbstractAsyncContextManager[PageLike]:
        """Own one page through exit, including cancellation, and guard every navigation."""
        ...


def _setting(source: str, env: Mapping[str, str], key: str, default: str) -> str:
    global_key = "MARKETPLACE_BROWSER_" + key
    return env.get(f"{global_key}_{source.upper()}", env.get(global_key, default)).strip().lower()


class BrowserStrategy(StrEnum):
    HTTP_FIRST = "http_first"
    BROWSER_FIRST = "browser_first"
    BROWSER_ONLY = "browser_only"
    AUTO = "auto"

    @classmethod
    def from_env(cls, source: str, env: Mapping[str, str]) -> BrowserStrategy:
        return cls(_setting(source, env, "STRATEGY", cls.HTTP_FIRST))


@dataclass(frozen=True)
class BrowserPolicy:
    providers: tuple[str, ...] = ("chrome_cdp",)
    strategy: BrowserStrategy = BrowserStrategy.HTTP_FIRST

    @classmethod
    def from_env(cls, source: str, env: Mapping[str, str]) -> BrowserPolicy:
        first = _setting(source, env, "PROVIDER", "chrome_cdp")
        extra = _setting(source, env, "FALLBACK", "")
        if len(extra) > 256:
            raise ValueError("invalid browser fallback list")
        names = [first, *(item.strip() for item in extra.split(",") if extra)]
        if len(names) > 8 or not all(BROWSER_NAME.fullmatch(name) for name in names):
            raise ValueError("invalid browser provider")
        return cls(tuple(dict.fromkeys(names)), BrowserStrategy.from_env(source, env))

    def route_order(self, *, http: bool, browser: bool) -> tuple[str, ...]:
        """Requested preference among available tiers, not a connector dispatch order or retry policy."""
        if self.strategy == BrowserStrategy.BROWSER_ONLY:
            return ("browser",) if browser else ()
        routes = ("browser", "http") if self.strategy == BrowserStrategy.BROWSER_FIRST else ("http", "browser")
        return tuple(route for route in routes if (http if route == "http" else browser))


def restrict_hosts(hosts: Collection[str], registered: Collection[str]) -> frozenset[str]:
    """Keep only equal or narrower policy entries. Never expand a caller’s host list."""
    suffixes = tuple(item for item in registered if item.startswith("."))
    return frozenset(host for host in hosts if host in registered or host.endswith(suffixes))


def source_for_policy(allowed_hosts: Collection[str]) -> str | None:
    """Use the connector’s explicit allowlist, never infer authority from a user URL."""
    hosts = frozenset(host.lower().removesuffix(".") for host in allowed_hosts)
    if not hosts:
        return None
    matches = [
        spec.name for spec in SOURCES if spec.kind == "marketplace" and restrict_hosts(hosts, spec.hosts) == hosts
    ]
    return matches[0] if len(matches) == 1 else None


# START_BLOCK_SOURCE_OPERATIONS
# Only Pyaterochka has a registered, non-scripted projection equivalent to its single
# render_json extractor. Other extractors cannot be sent to an agent-owned browser.
SNAPSHOT_SOURCES = frozenset({"pyaterochka"})
_FETCH = frozenset({"av", "avito", "cian", "dixy", "goldapple", "lamoda", "lenta", "megamarket", "ozon", "perekrestok"})
_QUERY_POST = frozenset({"cian", "lamoda", "lenta", "megamarket", "perekrestok"})


def browser_requirements(source: str, *, env: Mapping[str, str], live_page: bool = False) -> frozenset[Capability]:
    spec = BY_NAME.get(source)
    route = source_route(source, env=env)
    if spec is None or spec.kind != "marketplace" or route == "api":
        return frozenset()
    needs = set(PUBLIC_READ)
    if live_page or source not in SNAPSHOT_SOURCES:
        needs.add(Capability.JAVASCRIPT)
    if spec.requires_login:
        needs.add(Capability.PERSISTENT_SESSION)
    if route not in {"cdp", "dom"} or source == "avito":
        needs.add(Capability.NATIVE_FALLBACK)
    if source == "petrovich":
        # Its catalog GET goes to a separately registered, non-navigation API host.
        needs.add(Capability.REGISTERED_API_FETCH)
    elif source in _FETCH:
        needs.add(Capability.SAME_ORIGIN_FETCH)
    if source in _QUERY_POST:
        needs.add(Capability.QUERY_POST)
    if source == "aliexpress":
        needs.add(Capability.OWNED_POPUP)
    if source in {"taobao", "lamoda"}:
        needs.add(Capability.MANUAL_HANDOFF)
    return frozenset(needs)


# END_BLOCK_SOURCE_OPERATIONS


@dataclass(frozen=True)
class Selection:
    provider: ProviderStatus | None
    reason: str | None = None
    missing: frozenset[Capability] = frozenset()


# START_CONTRACT: select_provider
# PURPOSE: Pick an explicitly permitted compatible provider once before any read.
# INPUTS: Ordered policy, local ability snapshots, common or per-provider required operations.
# OUTPUTS: A provider or a closed decision; reason/missing explain the rejected primary.
# SIDE_EFFECTS: None. Disabled authority or a broken status never grants access elsewhere.
# END_CONTRACT: select_provider
def select_provider(
    policy: BrowserPolicy,
    statuses: Mapping[str, ProviderStatus],
    required: frozenset[Capability] | Mapping[str, frozenset[Capability]],
) -> Selection:
    reason = None
    missing: frozenset[Capability] = frozenset()
    for name in policy.providers:
        status = statuses.get(name)
        needs = required.get(name) if isinstance(required, Mapping) else required
        if status is None or needs is None:
            return Selection(None, "invalid_configuration")
        if status.status in {"disabled", "failed"}:
            return Selection(None, status.status)
        absent = needs - status.capabilities
        if status.available is not False and not absent:
            return Selection(status, reason, missing)
        if reason is None:
            reason = "unavailable" if status.status == "unavailable" else "incompatible"
            missing = absent
    return Selection(None, reason, missing)
