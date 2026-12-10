"""One registry of the marketplace sources this release ships.

The fact "the project knows about marketplace X" used to live in about fifteen
places — the unified mount table, the capability table, the per-source CLI
config keys, the selfcheck table, the unblock page map, compare's card-tool and
searchable lists, the drift-probe script, the stdio end-to-end expected counts,
the workspace manifests and the CI tables. Every one of them had to be
remembered when a source was added, and the audit of 2026-11-01 found they had
already drifted apart (CI listed a source its own import table did not).

This module is that fact, once, as plain data: one ``SourceSpec`` per server
this repository ships. It imports nothing from a connector, so a caller can
read it without mounting anything — that is the reason it lives in mcp-core
rather than next to the unified server (see ``capabilities.py``, which needs the
same freedom for the operator CLI). The derived tables below are what the
callers read; a caller that needs a list this module does not derive should add
it here rather than copy the facts out again.

Not every site can import Python. ``pyproject.toml``, ``.github/workflows/ci.yml``
and ``server.json`` are data for other tools; ``marketplace_connector/server.py``'s
``mounts`` table, ``compare_connector/server.py``'s ``SEARCHABLE`` and
``scripts/diagnose_drift.py``'s ``SOURCES`` are parsed out of their source by
existing tests. Those sites stay literal, and ``test_source_registry_parity.py``
pins each of them to this registry so a drift fails the suite instead of
shipping.
"""
# START_MODULE_CONTRACT
# PURPOSE: Declare every shipped source once and derive the tables its callers read.
# SCOPE: Static source data, page/fetch host policies, configuration-aware routes and shared schema descriptions;
#        no imports of connectors and no changes to source selection or public types.
# DEPENDS: mcp_core.source_spec, mcp_core.sources_core, mcp_core.sources_grocery, mcp_core.sources_verticals, mcp_core.sources_digital; stdlib os,collections.abc,typing.
# LINKS: M-SOURCES; M-SOURCE-SPEC; M-SOURCES-CORE; M-SOURCES-GROCERY; M-SOURCES-VERTICALS; M-SOURCES-DIGITAL; M-SOURCE-SELECTION; M-CAPABILITIES; M-UNBLOCK; M-MARKETPLACE; M-COMPARE;
#        R-COMPARE-SOURCE-SELECTION.descriptions; R-SOURCE-CATEGORY-PRESETS.registry; R-MARKETPLACE-PRICE-WORDING; R-ERROR-NEXT-STEP; R-NAV-HOSTS.invariant; R-NAV-HOSTS.kept-inputs.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# SourceSpec: Re-exported from mcp_core.source_spec.
# SOURCES: The registry, in unified mount order.
# BY_NAME: Registry lookup by canonical source name.
# MOUNTS: (mount name, module path) rows the unified server mounts.
# MOUNTABLE: Canonical names MARKETPLACE_SOURCES may select.
# CAPABILITIES: Per-source access tier, CDP/login needs, currency and text search.
# KNOWN_CATEGORIES: Canonical category preset vocabulary (including grocery ready for incoming grocery stores).
# SOURCE_CATEGORIES: Marketplace name -> declared category tuple.
# CATEGORY_PRESETS: Category name -> canonical marketplace tuple derived from SOURCES.
# source_route: The route a source takes now, following its configuration.
# wb_route: The route WB takes with a given transport and fallback setting.
# ALIASES: Accepted spellings mapped to canonical source names.
# SELFCHECKS: (name, module path, selfcheck function) rows the operator CLI runs.
# CONFIG_SERVERS: (config key, console script, note) rows the per-source client config uses.
# UNBLOCK_PAGES: Browser-backed source -> page a human opens to pass its check.
# LOGIN_UNBLOCK_SOURCES: Sources whose wall is a login rather than a bot check.
# DRIFT_PROBE_SOURCES: Sources scripts/diagnose_drift.py can probe.
# COMPARE_SOURCES: Sources compare_prices searches, in registry order.
# COMPARE_SOURCE_NAMES: Text-search comparison source names for import-time schema descriptions.
# MARKETPLACE_PRICE_WORDING: One qualification for marketplace old-price and discount descriptions.
# CARD_TOOL_NAMES: Source -> card tool compare uses to inspect one offer.
# FOREIGN_CURRENCY_SOURCES: Compare sources that do not quote roubles.
# END_MODULE_MAP

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

from mcp_core.source_spec import SourceSpec
from mcp_core.sources_core import CORE_MARKETPLACE_SOURCES
from mcp_core.sources_digital import DIGITAL_SOURCES
from mcp_core.sources_grocery import GROCERY_SOURCES
from mcp_core.sources_verticals import VERTICAL_SOURCES

__all__ = [
    "ALIASES",
    "BY_NAME",
    "CAPABILITIES",
    "CARD_TOOL_NAMES",
    "CATEGORY_PRESETS",
    "COMPARE_SOURCES",
    "COMPARE_SOURCE_NAMES",
    "CONFIG_SERVERS",
    "DRIFT_PROBE_SOURCES",
    "FOREIGN_CURRENCY_SOURCES",
    "KNOWN_CATEGORIES",
    "LOGIN_UNBLOCK_SOURCES",
    "MARKETPLACE_PRICE_WORDING",
    "MOUNTABLE",
    "MOUNTS",
    "SELFCHECKS",
    "SOURCES",
    "SOURCE_CATEGORIES",
    "UNBLOCK_PAGES",
    "SourceSpec",
    "source_route",
    "wb_route",
]


# START_BLOCK_SOURCE_REGISTRY
# Registry order is unified mount order: the operator-facing tables derived
# below keep the order their callers already printed, and a new source is added
# here in the position its tools should appear.
SOURCES: tuple[SourceSpec, ...] = (
    *CORE_MARKETPLACE_SOURCES,
    *GROCERY_SOURCES,
    *VERTICAL_SOURCES,
    *DIGITAL_SOURCES,
    SourceSpec(
        name="compare",
        kind="profile",
        package="compare-connector",
        module="compare_connector.server",
        console_script="compare-mcp",
        tool_prefix="compare_",
        mount="compare",
        config_key="compare-prices",
        tools=9,
        note="fans out across all of the above",
    ),
    # The project's own faces: no marketplace of their own, not selectable by
    # MARKETPLACE_SOURCES, but they are shipped servers with console scripts and
    # skills, so the registry has to know them (a package without a record is
    # exactly what the parity test refuses).
    SourceSpec(
        name="marketplace",
        kind="profile",
        package="marketplace-connector",
        module="marketplace_connector.server",
        console_script="marketplace-mcp",
        tool_prefix="",
        tools=123,
    ),
)

BY_NAME: dict[str, SourceSpec] = {spec.name: spec for spec in SOURCES}
# END_BLOCK_SOURCE_REGISTRY


def _mounted() -> tuple[SourceSpec, ...]:
    return tuple(spec for spec in SOURCES if spec.mount is not None)


def _comparable() -> tuple[SourceSpec, ...]:
    return tuple(spec for spec in _mounted() if spec.card_tool is not None)


def _mount_rows() -> tuple[tuple[str, str], ...]:
    """(mount name, module path) rows, with the optional mount name narrowed."""
    rows: list[tuple[str, str]] = []
    for spec in SOURCES:
        if spec.mount is not None:
            rows.append((spec.mount, spec.module))
    return tuple(rows)


def _card_tools() -> dict[str, str]:
    """Source -> card tool, keeping the registry's order."""
    tools: dict[str, str] = {}
    for spec in SOURCES:
        if spec.card_tool is not None:
            tools[spec.name] = spec.card_tool
    return tools


def _selfcheck_rows() -> tuple[tuple[str, str, str], ...]:
    """(source, module path, selfcheck function) rows in registry order."""
    rows: list[tuple[str, str, str]] = []
    for spec in SOURCES:
        if spec.selfcheck is not None:
            rows.append((spec.name, spec.module, spec.selfcheck))
    return tuple(rows)


def _config_rows() -> tuple[tuple[str, str, str], ...]:
    """(config key, console script, note) rows in registry order."""
    rows: list[tuple[str, str, str]] = []
    for spec in SOURCES:
        if spec.config_key is not None:
            rows.append((spec.config_key, spec.console_script, spec.note))
    return tuple(rows)


def _unblock_pages() -> dict[str, str]:
    """Browser-backed source -> page a human opens, in registry order."""
    pages: dict[str, str] = {}
    for spec in SOURCES:
        if spec.unblock_page is not None:
            pages[spec.name] = spec.unblock_page
    return pages


# The unified server's mount table. Kept as a function of the registry rather
# than a second literal: MARKETPLACE_SOURCES and this table must name the same
# vocabulary, or a selected source silently mounts nothing.
MOUNTS: tuple[tuple[str, str], ...] = _mount_rows()

# Canonical names MARKETPLACE_SOURCES may select: everything the unified server
# mounts. The project's own profile servers (compare excepted) are not sources.
MOUNTABLE: frozenset[str] = frozenset(spec.name for spec in _mounted())

CAPABILITIES: dict[str, dict[str, Any]] = {
    spec.name: {
        "access": spec.access,
        "requires_cdp": spec.requires_cdp,
        "requires_login": spec.requires_login,
        "currency": spec.currency,
        "text_search": spec.text_search,
    }
    for spec in SOURCES
    if spec.kind == "marketplace"
}

# R-SOURCE-CATEGORY-PRESETS: canonical category vocabulary and derived preset map.
# "grocery" is registered up front so @grocery works cleanly as grocery connectors land.
_BASE_CATEGORIES: tuple[str, ...] = (
    "general",
    "hardware",
    "electronics",
    "fashion",
    "kids",
    "classifieds",
    "real_estate",
    "cross_border",
    "aggregator",
    "grocery",
    "pharmacy",
    "books",
    "diy",
    "beauty",
    "digital",
)
KNOWN_CATEGORIES: tuple[str, ...] = tuple(
    dict.fromkeys((*_BASE_CATEGORIES, *(category for spec in SOURCES for category in spec.categories)))
)
SOURCE_CATEGORIES: dict[str, tuple[str, ...]] = {
    spec.name: spec.categories for spec in SOURCES if spec.kind == "marketplace"
}
CATEGORY_PRESETS: dict[str, tuple[str, ...]] = {
    category: tuple(spec.name for spec in SOURCES if spec.kind == "marketplace" and category in spec.categories)
    for category in KNOWN_CATEGORIES
}
# The static table above says what a source's TIER is. Whether the browser is
# actually involved is a configuration question, so it lives in the effective
# capability fields and not here.


# The route a source takes. Every source but Wildberries has a fixed one;
# WB's is configured, because its API hosts refuse some addresses and the
# connector then reads the same pages through the operator's Chrome.
ROUTE_API = "api"
ROUTE_CDP = "cdp"
ROUTE_DOM = "dom"
ROUTE_API_THEN_DOM = "api_then_dom"


def wb_route(transport: str, dom_fallback: bool) -> str:
    """The route WB takes with this transport and fallback setting.

    One implementation for the connector and for the inventory, so the two
    cannot disagree: ``dom`` reads WB through the scraping Chrome, ``api``
    uses the public JSON hosts only, and ``api_then_dom`` tries the API first
    and falls back to the browser when WB refuses this address.
    """
    if (transport or "").strip().lower() == ROUTE_DOM:
        return ROUTE_DOM
    return ROUTE_API_THEN_DOM if dom_fallback else ROUTE_API


def source_route(name: str, *, env: Mapping[str, str] | None = None) -> str:
    """The route a source takes now, following its configuration.

    The environment is read here rather than in the connector so that a
    caller can ask the question without importing anything (the operator CLI
    must not mount the connectors). A caller that HAS the source's own
    settings — the WB connector, which may read them from a .env file —
    passes them through ``wb_route`` instead.
    """
    environ = os.environ if env is None else env
    if name == "wildberries":
        transport = (environ.get("WB_TRANSPORT") or ROUTE_API).strip().lower()
        fallback = (environ.get("WB_DOM_FALLBACK") or "1").strip().lower() not in {"0", "false", "no", "off"}
        return wb_route(transport, fallback)
    spec = BY_NAME.get(name)
    if spec is None:
        return "unknown"
    if spec.access == "cdp":
        return ROUTE_CDP
    if spec.access == "http_or_cdp":
        return "http_then_cdp"
    if spec.access == "graphql_or_cdp":
        return "graphql_then_cdp"
    return ROUTE_API


ALIASES: dict[str, str] = {alias: spec.name for spec in SOURCES for alias in spec.aliases}

SELFCHECKS: tuple[tuple[str, str, str], ...] = _selfcheck_rows()

CONFIG_SERVERS: tuple[tuple[str, str, str], ...] = _config_rows()

UNBLOCK_PAGES: dict[str, str] = _unblock_pages()

LOGIN_UNBLOCK_SOURCES: frozenset[str] = frozenset(spec.name for spec in SOURCES if spec.login_wall)

DRIFT_PROBE_SOURCES: frozenset[str] = frozenset(spec.name for spec in SOURCES if spec.drift_probe)

# A source takes part in comparison exactly when it exposes a card tool compare
# can call: the search adapters and the card adapters have to come in pairs, or
# compare advertises a source whose offers it cannot verify.
COMPARE_SOURCES: tuple[str, ...] = tuple(spec.name for spec in _comparable())

CARD_TOOL_NAMES: dict[str, str] = _card_tools()

FOREIGN_CURRENCY_SOURCES: tuple[str, ...] = tuple(spec.name for spec in _comparable() if spec.currency != "rub")

# START_BLOCK_SCHEMA_DESCRIPTIONS
# Card-only sources remain available for verification, but compare_prices cannot
# query them by text. Describe the queryable registry subset at import time.
COMPARE_SOURCE_NAMES: str = ", ".join(name for name in COMPARE_SOURCES if BY_NAME[name].text_search)

# Models keep their native field meanings (including computed discount fallback)
# and share this qualification: a displayed reference is not verified history.
MARKETPLACE_PRICE_WORDING: str = "as the marketplace shows it; not a verified previous price"
# END_BLOCK_SCHEMA_DESCRIPTIONS
