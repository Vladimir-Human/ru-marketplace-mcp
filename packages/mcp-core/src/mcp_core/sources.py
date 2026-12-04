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
# DEPENDS: stdlib dataclasses,os,typing.
# LINKS: M-SOURCES; M-SOURCE-SELECTION; M-CAPABILITIES; M-UNBLOCK; M-MARKETPLACE; M-COMPARE;
#        R-COMPARE-SOURCE-SELECTION.descriptions; R-SOURCE-CATEGORY-PRESETS.registry; R-MARKETPLACE-PRICE-WORDING; R-ERROR-NEXT-STEP; R-NAV-HOSTS.invariant; R-NAV-HOSTS.kept-inputs.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# SourceSpec: One shipped server's identity, wiring, categories and access facts; page hosts default centrally to fetch hosts.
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
from dataclasses import dataclass
from typing import Any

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
@dataclass(frozen=True)
class SourceSpec:
    """What the project knows about one shipped server.

    ``name`` is the canonical vocabulary: it is what ``MARKETPLACE_SOURCES``
    accepts (through ``aliases``), what compare reports as a source, what
    ``doctor`` prints and what ``UNBLOCK_PAGES`` is keyed by. The unified server
    mounts under ``mount`` instead, because its table predates that vocabulary
    (``yandex``, ``detmir``) and renaming it would rename mounted tools.

    Facts that only one caller needs still live here, because the point of the
    registry is that adding the seventeenth source is one record rather than
    seventeen edits: ``tools`` is the model-facing tool count the stdio check
    and the CI inventory assert, ``note`` is the one line the per-source client
    config prints, ``drift_probe`` says whether ``scripts/diagnose_drift.py``
    can probe it.
    """

    name: str
    package: str
    module: str
    console_script: str
    # The prefix every tool of this server carries. It is the name its tools
    # were named in, which for three sources is neither the canonical name nor
    # the mount name (wb_, detmir_, yandex_), so it is recorded, not derived.
    tool_prefix: str = ""
    # Every fetch host; only a leading dot admits subdomains (R-NAV-HOSTS.invariant).
    hosts: tuple[str, ...] = ()
    # User links, browser navigation and redirects; an unset policy equals hosts.
    page_hosts: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    kind: str = "marketplace"
    # Unified mount name; None means this server is not mounted as a source.
    mount: str | None = None
    # Per-source client config key (`marketplace-mcp install --per-source`).
    config_key: str | None = None
    selfcheck: str | None = None
    card_tool: str | None = None
    tools: int = 0
    # Error recovery reads these attributes of the already-loaded source module;
    # mcp_core never imports a connector or copies its configurable pacing value.
    pacing_floor_paths: tuple[str, ...] = ("_min_gap",)
    listing_tool: str | None = None
    auth_setting: str | None = None
    # False where a rate limit is the source's policy rather than a pause to wait
    # out (Citilink's 429, #249): the error's next step says not to retry.
    retry_rate_limit: bool = True
    # Access metadata, present for kind="marketplace" only.
    access: str = ""
    # The browser is unavoidable for this source: it cannot answer without it.
    requires_cdp: bool = False

    requires_login: bool = False
    currency: str = ""
    text_search: bool = False
    unblock_page: str | None = None
    login_wall: bool = False
    drift_probe: bool = False
    # Classifieds: a search row never states new or used, only the card does (R-COMPARE-CONDITION-ON-CARD).
    condition_on_card: bool = False
    # Category preset memberships (R-SOURCE-CATEGORY-PRESETS); empty for profile servers.
    categories: tuple[str, ...] = ()
    note: str = ""

    def __post_init__(self) -> None:
        if not self.page_hosts:
            object.__setattr__(self, "page_hosts", self.hosts)


# Registry order is unified mount order: the operator-facing tables derived
# below keep the order their callers already printed, and a new source is added
# here in the position its tools should appear.
SOURCES: tuple[SourceSpec, ...] = (
    SourceSpec(
        name="wildberries",
        hosts=(
            "www.wildberries.ru",
            "wildberries.ru",
            "card.wb.ru",
            "search.wb.ru",
            "catalog.wb.ru",
            "feedbacks2.wb.ru",
            "feedbacks1.wb.ru",
            "questions.wildberries.ru",
            "search-goods.wildberries.ru",
            ".wbbasket.ru",  # SKU-dependent basket-N hosts and static-basket mirrors serve JSON.
        ),
        page_hosts=("www.wildberries.ru", "wildberries.ru"),
        listing_tool="wb_search",
        pacing_floor_paths=("_min_gap", "_settings.dom_min_gap"),
        aliases=("wb",),
        package="wb-connector",
        module="wb_connector.server",
        console_script="wb-mcp",
        tool_prefix="wb_",
        mount="wildberries",
        config_key="wildberries",
        selfcheck="wb_selfcheck",
        card_tool="wb_card",
        tools=8,
        access="anonymous_http",
        currency="rub",
        text_search=True,
        categories=("general",),
        # WB's route is CONFIGURABLE (WB_TRANSPORT / WB_DOM_FALLBACK): the
        # browser is not part of its static tier, so the inventory follows the
        # mode instead of this column (source_route).
        note="anonymous HTTP — availability depends on your network",
    ),
    SourceSpec(
        name="ozon",
        hosts=(
            "ozon.ru",
            ".ozon.ru",  # Inputs on any ozon.ru subdomain were accepted before P1-13 (mobile/regional links).
        ),
        listing_tool="ozon_search",
        package="ozon-connector",
        module="ozon_connector.server",
        console_script="ozon-mcp",
        tool_prefix="ozon_",
        mount="ozon",
        config_key="ozon",
        selfcheck="ozon_selfcheck",
        card_tool="ozon_card",
        tools=3,
        access="http_or_cdp",
        currency="rub",
        text_search=True,
        categories=("general",),
        # The browser tier opens the site root and fetches the search JSON from
        # inside that page (ozon_connector/server.py).
        unblock_page="https://www.ozon.ru/",
        note="needs your Chrome for tier 2 — see docs/CDP_SETUP.md",
    ),
    SourceSpec(
        name="yandex_market",
        hosts=("market.yandex.ru",),
        listing_tool="yandex_search",
        pacing_floor_paths=("_limiter.min_gap_s",),
        aliases=("yandex", "ym"),
        package="yandex-connector",
        module="yandex_connector.server",
        console_script="yandex-mcp",
        tool_prefix="yandex_",
        mount="yandex",
        config_key="yandex-market",
        selfcheck="yandex_selfcheck",
        card_tool="yandex_card",
        tools=2,
        access="anonymous_http",
        currency="rub",
        text_search=True,
        categories=("general",),
        note="anonymous HTTP",
    ),
    SourceSpec(
        name="detsky_mir",
        hosts=(
            "api.detmir.ru",
            "www.detmir.ru",
            "detmir.ru",  # Existing canonical card-URL alias accepted by the compare router.
        ),
        page_hosts=("www.detmir.ru", "detmir.ru"),
        listing_tool="detmir_category",
        pacing_floor_paths=("_limiter.min_gap_s",),
        aliases=("detmir",),
        package="detmir-connector",
        module="detmir_connector.server",
        console_script="detmir-mcp",
        tool_prefix="detmir_",
        mount="detmir",
        config_key="detsky-mir",
        selfcheck="detmir_selfcheck",
        card_tool="detmir_card",
        tools=3,
        access="anonymous_http",
        currency="rub",
        text_search=False,
        categories=("kids",),
        note="anonymous HTTP",
    ),
    SourceSpec(
        name="avito",
        hosts=(
            "www.avito.ru",
            "avito.ru",
            ".img.avito.st",  # Opt-in listing-photo HTTP reads use these image CDN subdomains.
        ),
        page_hosts=("www.avito.ru", "avito.ru"),
        listing_tool="avito_search",
        package="avito-connector",
        module="avito_connector.server",
        console_script="avito-mcp",
        tool_prefix="avito_",
        mount="avito",
        config_key="avito",
        selfcheck="avito_selfcheck",
        card_tool="avito_card",
        condition_on_card=True,
        tools=3,
        access="cdp",
        requires_cdp=True,
        currency="rub",
        text_search=True,
        categories=("classifieds",),
        # The items API is fetched from a page opened at the root.
        unblock_page="https://www.avito.ru/",
        note="needs your Chrome — IP firewall",
    ),
    SourceSpec(
        name="taobao",
        hosts=(
            "taobao.com",
            ".taobao.com",  # Inputs on any taobao.com subdomain were accepted before P1-13 (mobile/regional links).
        ),
        listing_tool="taobao_search",
        package="taobao-connector",
        module="taobao_connector.server",
        console_script="taobao-mcp",
        tool_prefix="taobao_",
        mount="taobao",
        config_key="taobao",
        selfcheck="taobao_selfcheck",
        card_tool="taobao_card",
        tools=2,
        access="cdp",
        requires_cdp=True,
        requires_login=True,
        # Yuan sources rank separately from ruble ones: a baked-in CNY→RUB rate
        # would go silently stale, and ranking a stale conversion against live
        # ruble prices fabricates bargains (compare.FOREIGN_CURRENCY_SOURCES).
        currency="cny",
        text_search=True,
        categories=("cross_border",),
        # The wall is a login, so the human goes straight to the login page.
        unblock_page="https://login.taobao.com/member/login.jhtml",
        login_wall=True,
        drift_probe=True,
        note="needs your Chrome — signed API",
    ),
    SourceSpec(
        name="megamarket",
        hosts=(
            "megamarket.ru",
            ".megamarket.ru",  # The pre-P1-13 card parser accepted own-domain subdomain links too.
        ),
        listing_tool="megamarket_search",
        package="megamarket-connector",
        module="megamarket_connector.server",
        console_script="megamarket-mcp",
        tool_prefix="megamarket_",
        mount="megamarket",
        config_key="megamarket",
        selfcheck="megamarket_selfcheck",
        card_tool="megamarket_card",
        tools=2,
        access="cdp",
        requires_cdp=True,
        requires_login=True,
        currency="rub",
        text_search=True,
        categories=("general",),
        # The wall is an unauthenticated session; the home page carries the
        # login entry point.
        unblock_page="https://megamarket.ru/",
        login_wall=True,
        drift_probe=True,
        note="needs your Chrome — ServicePipe",
    ),
    SourceSpec(
        name="lamoda",
        hosts=(
            "www.lamoda.ru",
            "lamoda.ru",
            ".lamoda.ru",  # The pre-P1-13 SKU parser accepted own-domain subdomain links too.
        ),
        listing_tool="lamoda_search",
        package="lamoda-connector",
        module="lamoda_connector.server",
        console_script="lamoda-mcp",
        tool_prefix="lamoda_",
        mount="lamoda",
        config_key="lamoda",
        selfcheck="lamoda_selfcheck",
        card_tool="lamoda_card",
        tools=2,
        access="graphql_or_cdp",
        currency="rub",
        text_search=True,
        categories=("fashion",),
        # Search is rendered in Chrome at this URL.
        unblock_page="https://www.lamoda.ru/catalogsearch/result/?q=%D0%BA%D1%80%D0%BE%D1%81%D1%81%D0%BE%D0%B2%D0%BA%D0%B8",
        drift_probe=True,
        note="cards anonymous; search needs your Chrome",
    ),
    SourceSpec(
        name="dns",
        hosts=(
            "dns-shop.ru",
            ".dns-shop.ru",  # Inputs on any dns-shop.ru subdomain were accepted before P1-13 (mobile/regional links).
        ),
        listing_tool="dns_search",
        package="dns-connector",
        module="dns_connector.server",
        console_script="dns-mcp",
        tool_prefix="dns_",
        mount="dns",
        config_key="dns",
        selfcheck="dns_selfcheck",
        card_tool="dns_card",
        tools=2,
        access="cdp",
        requires_cdp=True,
        currency="rub",
        text_search=True,
        categories=("electronics", "hardware"),
        # The selfcheck renders this search URL.
        unblock_page="https://www.dns-shop.ru/search/?q=%D0%BD%D0%BE%D1%83%D1%82%D0%B1%D1%83%D0%BA",
        drift_probe=True,
        note="needs your Chrome — Qrator proof-of-work",
    ),
    SourceSpec(
        name="citilink",
        hosts=(
            "citilink.ru",
            ".citilink.ru",  # Inputs on any citilink.ru subdomain were accepted before P1-13 (mobile/regional links).
        ),
        listing_tool="citilink_search",
        retry_rate_limit=False,
        package="citilink-connector",
        module="citilink_connector.server",
        console_script="citilink-mcp",
        tool_prefix="citilink_",
        mount="citilink",
        config_key="citilink",
        selfcheck="citilink_selfcheck",
        card_tool="citilink_card",
        tools=2,
        access="cdp",
        requires_cdp=True,
        currency="rub",
        text_search=True,
        categories=("electronics", "hardware"),
        # The selfcheck renders this search URL.
        unblock_page="https://www.citilink.ru/search/?text=%D0%BD%D0%BE%D1%83%D1%82%D0%B1%D1%83%D0%BA",
        drift_probe=True,
        note="needs your Chrome — Qrator",
    ),
    SourceSpec(
        name="aliexpress",
        hosts=(
            "aliexpress.ru",
            ".aliexpress.ru",  # Inputs on any aliexpress.ru subdomain were accepted before P1-13 (mobile/regional links).
        ),
        listing_tool="aliexpress_search",
        aliases=("ali",),
        package="aliexpress-connector",
        module="aliexpress_connector.server",
        console_script="aliexpress-mcp",
        tool_prefix="aliexpress_",
        mount="aliexpress",
        config_key="aliexpress",
        selfcheck="aliexpress_selfcheck",
        card_tool="aliexpress_card",
        tools=2,
        access="cdp",
        requires_cdp=True,
        currency="rub",
        text_search=True,
        categories=("cross_border",),
        # The selfcheck renders this landing page.
        unblock_page="https://aliexpress.ru/wholesale?SearchText=%D1%87%D0%B0%D1%81%D1%8B",
        note="needs your Chrome — AliExpress Russia",
    ),
    SourceSpec(
        name="cian",
        hosts=(
            "www.cian.ru",
            "cian.ru",
            ".cian.ru",  # Existing www-to-regional redirects and the api.cian.ru search endpoint.
        ),
        listing_tool="cian_search",
        package="cian-connector",
        module="cian_connector.server",
        console_script="cian-mcp",
        tool_prefix="cian_",
        mount="cian",
        config_key="cian",
        selfcheck="cian_selfcheck",
        tools=2,
        access="cdp",
        requires_cdp=True,
        currency="rub",
        # Real estate, not goods: search is by filters (deal, type, region,
        # rooms, price, area), never by text, and it takes no part in
        # compare_prices.
        text_search=False,
        categories=("real_estate",),
        # Search POSTs to api.cian.ru from a page opened at the root.
        unblock_page="https://www.cian.ru/",
        note="real estate; needs your Chrome — WAF by IP",
    ),
    SourceSpec(
        name="regard",
        hosts=("www.regard.ru", "regard.ru"),
        listing_tool="regard_search",
        pacing_floor_paths=("_limiter.min_gap_s",),
        package="regard-connector",
        module="regard_connector.server",
        console_script="regard-mcp",
        tool_prefix="regard_",
        mount="regard",
        config_key="regard",
        selfcheck="regard_selfcheck",
        card_tool="regard_card",
        tools=2,
        access="anonymous_http",
        currency="rub",
        text_search=True,
        categories=("hardware", "electronics"),
        note="anonymous HTTP — PC hardware & electronics",
    ),
    SourceSpec(
        name="compday",
        hosts=("www.compday.ru", "compday.ru"),
        listing_tool="compday_search",
        pacing_floor_paths=("_limiter.min_gap_s",),
        aliases=("compday.ru",),
        package="compday-connector",
        module="compday_connector.server",
        console_script="compday-mcp",
        tool_prefix="compday_",
        mount="compday",
        config_key="compday",
        selfcheck="compday_selfcheck",
        card_tool="compday_card",
        tools=2,
        access="anonymous_http",
        currency="rub",
        text_search=True,
        categories=("hardware",),
        note="anonymous HTTP — Moscow PC hardware; card price on card, search shows cash price",
    ),
    SourceSpec(
        name="bit28",
        hosts=("28bit.ru", "www.28bit.ru"),
        listing_tool="bit28_search",
        pacing_floor_paths=("_limiter.min_gap_s",),
        aliases=("28bit", "28bit.ru"),
        package="bit28-connector",
        module="bit28_connector.server",
        console_script="bit28-mcp",
        tool_prefix="bit28_",
        mount="bit28",
        config_key="bit28",
        selfcheck="bit28_selfcheck",
        card_tool="bit28_card",
        tools=2,
        access="anonymous_http",
        currency="rub",
        text_search=True,
        categories=("hardware",),
        note="anonymous HTTP — Moscow PC hardware; cash-only retail for individuals",
    ),
    SourceSpec(
        name="mvideo",
        hosts=("www.mvideo.ru", "mvideo.ru"),
        listing_tool="mvideo_search",
        pacing_floor_paths=("_limiter.min_gap_s",),
        aliases=("mvid",),
        package="mvideo-connector",
        module="mvideo_connector.server",
        console_script="mvideo-mcp",
        tool_prefix="mvideo_",
        mount="mvideo",
        config_key="mvideo",
        selfcheck="mvideo_selfcheck",
        card_tool="mvideo_card",
        tools=2,
        access="anonymous_http",
        currency="rub",
        text_search=True,
        categories=("electronics",),
        note="anonymous HTTP BFF (Moscow default region)",
    ),
    SourceSpec(
        name="eldorado",
        hosts=("www.eldorado.ru", "eldorado.ru"),
        listing_tool="eldorado_search",
        pacing_floor_paths=("_limiter.min_gap_s",),
        aliases=("eldo",),
        package="eldorado-connector",
        module="eldorado_connector.server",
        console_script="eldorado-mcp",
        tool_prefix="eldorado_",
        mount="eldorado",
        config_key="eldorado",
        selfcheck="eldorado_selfcheck",
        card_tool="eldorado_card",
        tools=2,
        access="anonymous_http",
        currency="rub",
        text_search=True,
        categories=("electronics",),
        note="anonymous HTTP single-fetch data",
    ),
    SourceSpec(
        name="priceru",
        hosts=("price.ru", "www.price.ru"),
        listing_tool="priceru_search",
        pacing_floor_paths=("_limiter.min_gap_s",),
        aliases=("price_ru", "price.ru"),
        package="priceru-connector",
        module="priceru_connector.server",
        console_script="priceru-mcp",
        tool_prefix="priceru_",
        mount="priceru",
        config_key="priceru",
        selfcheck="priceru_selfcheck",
        card_tool="priceru_card",
        tools=2,
        access="anonymous_http",
        currency="rub",
        text_search=True,
        categories=("aggregator",),
        note="anonymous HTTP — Russian price aggregator (/v4/ JSON API)",
    ),
    SourceSpec(
        name="youla",
        hosts=("youla.ru", "www.youla.ru", "m.youla.ru", "api-gw.youla.ru", "api.youla.ru"),
        page_hosts=("youla.ru", "www.youla.ru", "m.youla.ru"),
        listing_tool="youla_search",
        pacing_floor_paths=("_limiter.min_gap_s",),
        aliases=("youla.ru",),
        package="youla-connector",
        module="youla_connector.server",
        console_script="youla-mcp",
        tool_prefix="youla_",
        mount="youla",
        config_key="youla",
        selfcheck="youla_selfcheck",
        card_tool="youla_card",
        condition_on_card=True,
        tools=2,
        access="anonymous_http",
        currency="rub",
        text_search=True,
        categories=("classifieds",),
        note="anonymous HTTP — Russian classifieds (condition_on_card=True)",
    ),
    SourceSpec(
        name="kns",
        hosts=("www.kns.ru", "kns.ru"),
        listing_tool="kns_search",
        pacing_floor_paths=("_limiter.min_gap_s",),
        aliases=("kns_ru",),
        package="kns-connector",
        module="kns_connector.server",
        console_script="kns-mcp",
        tool_prefix="kns_",
        mount="kns",
        config_key="kns",
        selfcheck="kns_selfcheck",
        card_tool="kns_card",
        tools=2,
        access="anonymous_http",
        currency="rub",
        text_search=True,
        categories=("hardware", "electronics"),
        note="anonymous HTTP — Moscow PC hardware discounter",
    ),
    SourceSpec(
        name="nix",
        hosts=("www.nix.ru", "nix.ru"),
        listing_tool="nix_search",
        pacing_floor_paths=("_limiter.min_gap_s",),
        aliases=("nix_ru",),
        package="nix-connector",
        module="nix_connector.server",
        console_script="nix-mcp",
        tool_prefix="nix_",
        mount="nix",
        config_key="nix",
        selfcheck="nix_selfcheck",
        card_tool="nix_card",
        tools=2,
        access="anonymous_http",
        currency="rub",
        text_search=True,
        categories=("hardware", "electronics"),
        note="anonymous HTTP — Moscow PC hardware supermarket (cp1251 cards + FastSearch)",
    ),
    SourceSpec(
        name="onlinetrade",
        hosts=("www.onlinetrade.ru", "onlinetrade.ru"),
        listing_tool="onlinetrade_search",
        aliases=("ot",),
        package="onlinetrade-connector",
        module="onlinetrade_connector.server",
        console_script="onlinetrade-mcp",
        tool_prefix="onlinetrade_",
        mount="onlinetrade",
        config_key="onlinetrade",
        selfcheck="onlinetrade_selfcheck",
        card_tool="onlinetrade_card",
        tools=2,
        access="cdp",
        requires_cdp=True,
        currency="rub",
        text_search=True,
        categories=("electronics", "hardware"),
        unblock_page="https://www.onlinetrade.ru/",
        drift_probe=True,
        note="needs your Chrome — ServicePipe",
    ),
    SourceSpec(
        name="compare",
        kind="profile",
        package="compare-connector",
        module="compare_connector.server",
        console_script="compare-mcp",
        tool_prefix="compare_",
        mount="compare",
        config_key="compare-prices",
        tools=5,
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
        tools=60,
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
