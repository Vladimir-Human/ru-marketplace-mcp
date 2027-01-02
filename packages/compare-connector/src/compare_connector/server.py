"""Concurrent cross-marketplace comparison MCP server. NEVER write to stdout in a stdio MCP server."""
# START_MODULE_CONTRACT
# PURPOSE: Compare marketplace offers, multi-item baskets and verify shortlisted source-native cards (R-COMPARE-FOREIGN-DETAIL).
# SCOPE: Read-only; import selected sources defensively; keep partial results. Rank everyday RUB (including Yandex RUR) and unit prices in decide, separately from conditional/foreign prices; @category presets; basket totals; Unicode relevance with bounded bundle-prefix modifiers/suffix phrases and direct negation; identity.
# KEYWORDS: listing receipt, paused shop, queued verification.
# REQUIREMENTS: R-COMPARE-SOURCE-SELECTION; R-SOURCE-CATEGORY-PRESETS; R-COMPARE-UNIT-PRICE; R-COMPARE-BASKET; R-FX-CBR; R-COMPARE-FROM-URL; R-PRICE-HISTORY; R-REVIEW-SIGNALS; R-COMPARE-CONDITIONAL-PRICE; R-COMPARE-VARIANT-IDENTITY; R-COMPARE-HARDWARE-VARIANTS; R-COMPARE-LANDED-DUTY; R-OZON-CUSTOMS-DUTY; R-COMPARE-RELEVANCE-BOUNDARIES; R-COMPARE-BUNDLE-NOUN-PHRASES; R-COMPARE-DEEP-TRAPS; R-NO-FABRICATION; R-OZON-SEARCH-NUMERIC; R-COMPARE-PRICE-CONTEXT; R-CACHE-AND-FAULT-ISOLATION.
# DEPENDS: FastMCP; mcp_core runtime/source_selection/sources/fx_cbr/price_history; basket (multi-item aggregation + bounded concurrency); customs (RF duty math); decide (the ranking decision); isolation (pre-flight cooldown fast-fail and isolated task gather); review_signals; source_error; grocery_location; url_compare; identity; models_output; unit_price; vision_policy; source servers.
# SCHEMA: R-COMPARE-SOURCE-SELECTION.descriptions names only registry sources supporting comparison text search.
# LINKS: R-NO-MCP-LOGGING; R-NAV-HOSTS.invariant; R-COMPARE-DEEP-TRAPS; R-COMPARE-HARDWARE-VARIANTS; R-COMPARE-LANDED-DUTY; R-COMPARE-VERIFY-PRICE-TYPE; R-COMPARE-LOCAL-NUMBERS; R-COMPARE-UNIT-PRICE; R-SOURCE-CATEGORY-PRESETS; R-COMPARE-BASKET; R-FX-CBR; R-COMPARE-FROM-URL; R-PRICE-HISTORY; R-REVIEW-SIGNALS; R-CACHE-AND-FAULT-ISOLATION.compare-isolation; M-COMPARE; M-COMPARE-BASKET; M-COMPARE-CUSTOMS; M-COMPARE-UNIT-PRICE; M-COMPARE-DECIDE; M-COMPARE-ISOLATION; M-FX-CBR; M-PRICE-HISTORY; M-URL-COMPARE; M-REVIEW-SIGNALS; M-WB; M-YANDEX; M-DETMIR; M-OZON; M-AVITO; M-TAOBAO; M-MEGAMARKET; M-LAMODA; M-DNS; M-CITILINK; M-ALIEXPRESS; M-MARKETPLACE; M-COMPARE-GROCERY-LOCATION; R-GROCERY-LOCATION.evidence.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _available_sources: Apply selection before defensive imports; report unavailable connectors.
# _require_selected: Reject explicit search/card sources disabled by the operator.
# _resolve_compare_sources: Expand explicit names and @category presets against searchable/selected/installed sources.
# adapt.py / adapters.py: OfferBatch, price/stock/card-id helpers, _search_* adapters, _read_ozon_card and _SEARCH_IMPLS.
# _run_source / _call_card_tool: Bound searches, report counts and structured failures, dispatch validated native cards.
# compare_prices, _record_prices: Share one basket gate for listings and cards. Preserve the history sample and check final age.
# compare_basket / basket_request: Share _compare_prices_core with compare_prices; only quantity plans supply line_cards.
# compare_from_url: Inspect a supported product URL and find cheaper comparable offers across other stores.
# compare_price_history: Read opt-in local SQLite price history and flag factual fake-discount anomalies.
# compare_review_signals: Compute pure statistical review authenticity and recurring defect signals.
# compare_verify_offer: Reject boolean expected prices before MCP coercion; verify only everyday RUB card amounts, never a route-only Eda quote (R-YANDEX-PRICE-ROLE).
# compare_sources: Report searchable/installed/deselected source capabilities, categories and @category presets.
# compare_browser_snapshot: Deliver a controlled browser snapshot using vision policy.
# END_MODULE_MAP

from __future__ import annotations

import datetime
import importlib
import json
import math
import os
import sys
from collections import OrderedDict
from collections.abc import Iterable
from contextvars import ContextVar
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.tools import ToolResult
from mcp.types import ImageContent, TextContent, ToolAnnotations
from mcp_core import resilience as R
from mcp_core.errors import BadRequestError, ConnectorError, ErrorCode, NotFoundError, raise_tool_error
from mcp_core.fx_cbr import resolve_eur_rub_rate as resolve_eur_rub_rate_with_cbr
from mcp_core.logging import log_event
from mcp_core.mcp_prompts import register_prompts
from mcp_core.output_schema import apply_compact_output_schemas
from mcp_core.price_history import (
    PriceHistoryResponse,
    PriceObservation,
    try_record_observations,
)
from mcp_core.price_history import (
    compare_price_history as _compare_price_history_impl,
)
from mcp_core.redact import redact_error_text as _redact
from mcp_core.resources import register_reference_resources
from mcp_core.runtime import browser_handoff_lifespan, current_client_scope
from mcp_core.source_selection import (
    VALID_PRESETS,
    SourceSelectionError,
    canonical,
    resolve_tokens,
    selected,
)

# Which sources compare searches, which card tool it verifies them with and
# which of them quote a foreign currency all come from the source registry.
# SEARCHABLE below is the one per-source list compare still spells out, because
# an existing test parses that literal; a parity test keeps it equal to the
# registry's text-search sources.
from mcp_core.sources import (
    BY_NAME,
    CARD_TOOL_NAMES,
    CATEGORY_PRESETS,
    COMPARE_SOURCE_NAMES,
    COMPARE_SOURCES,
    FOREIGN_CURRENCY_SOURCES,
)
from mcp_core.tracing import span
from pydantic import BeforeValidator, Field

from compare_connector import shopping
from compare_connector.adapt import (  # noqa: F401
    OfferBatch,
    _as_count,
    _as_price,
    _numeric_card_id,
    _quote_currency,
    _stock_from_label,
    _wb_product_url,
)
from compare_connector.adapters import (  # noqa: F401
    _ACTIVE_HOST,
    _read_ozon_card,
    _search_aliexpress,
    _search_avito,
    _search_bit28,
    _search_citilink,
    _search_compday,
    _search_dns,
    _search_eldorado,
    _search_kns,
    _search_lamoda,
    _search_megamarket,
    _search_mvideo,
    _search_nix,
    _search_onlinetrade,
    _search_ozon,
    _search_priceru,
    _search_regard,
    _search_taobao,
    _search_wildberries,
    _search_yandex,
    _search_youla,
)
from compare_connector.adapters import _SEARCH_IMPLS as _DEFAULT_SEARCH_IMPLS
from compare_connector.basket import BasketResponse, basket_source, line_cards, prepare_basket, run_compare_basket
from compare_connector.basket import validate_basket_items as validate_basket_items
from compare_connector.basket_lines import BasketItems, BasketPlan
from compare_connector.code_lookup import detect_product_code
from compare_connector.customs import resolve_eur_rub_rate
from compare_connector.decide import (  # noqa: F401
    ResponseOptions,
    _dedupe,
    _has_bundle_phrase_prefix,
    _has_bundle_phrase_suffix,
    _has_unrequested_marker,
    _looks_like_an_accessory,
    _looks_like_another_condition,
    _marker_pattern,
    _positive_marker_text,
    _ranks_in_rubles,
    _relevance_warnings,
    _size_mismatch_warning,
    build_response,
    customs_duty_note,
    decide_conditional_price,
    pick_card_candidate,
)
from compare_connector.freshness import grocery_card as _call_grocery_card  # noqa: F401
from compare_connector.grocery_location import quoted_eda_place
from compare_connector.identity import ProductIdentity, identity_from_mapping, match_product_identity
from compare_connector.intel_hooks import (  # noqa: F401
    WatchlistResponse,
    enrich_compare_response,
    render_compare_export,
    run_watchlist_action,
)
from compare_connector.isolation import gather_sources, parse_optional_timeout, run_isolated_source
from compare_connector.models_output import CompareResponse, MarketOffer, SourceOutcome
from compare_connector.query_norm import analyze_query
from compare_connector.review_signals import ReviewSignalsReport, analyze_review_signals
from compare_connector.source_error import _source_error  # noqa: F401
from compare_connector.source_meta import CARD_ARG_NAMES, build_source_notes
from compare_connector.url_compare import UrlCompareResponse
from compare_connector.url_compare import compare_from_url as _compare_from_url_impl
from compare_connector.vision_policy import client_vision_hint, resolve_image_delivery
from compare_connector.watch_scan import run_watchlist_scan as run_watchlist_scan

SERVER_VERSION = "3.1.2"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")


def _parse_source_timeout(raw: str | None, default: float = 45.0) -> float:
    if raw is None or not raw.strip():
        return default
    try:
        parsed = float(raw.strip())
    except ValueError:
        return default
    return parsed if math.isfinite(parsed) and parsed > 0 else default


# Per-source ceiling. Yandex pages are ~2 MB and WB search occasionally stalls, so
# a slow source must not hold the whole comparison hostage.
SOURCE_TIMEOUT_S = _parse_source_timeout(os.environ.get("COMPARE_SOURCE_TIMEOUT"))
# Optional overall gather ceiling; None keeps per-source ceilings authoritative.
OVERALL_TIMEOUT_S = parse_optional_timeout(os.environ.get("COMPARE_OVERALL_TIMEOUT"))

_MAX_TMALL_IDS = 512
_RECENT_TMALL_IDS: OrderedDict[str, None] = OrderedDict()


def _is_tmall_url(raw: str) -> bool:
    try:
        host = (urlsplit(raw.strip()).hostname or "").rstrip(".").lower()
    except ValueError:
        return False
    return host == "detail.tmall.com" or host.endswith(".tmall.com")


mcp = FastMCP(
    name="compare-connector",
    version=SERVER_VERSION,
    lifespan=browser_handoff_lifespan,
    instructions=(
        "Every tool's full field list and error codes are MCP resources (`guide://<source>/<tool>`); all error codes together are `marketplace://errors`."
    ),
)

# Source -> card tool, from the source registry: a source takes part in
# comparison exactly when it exposes a card tool compare can call. The private
# name stays because the card dispatch and the tests read it.
_CARD_TOOL_NAMES = CARD_TOOL_NAMES


# START_BLOCK_SOURCE_SELECTION
def _available_sources() -> dict[str, Any]:
    """Import selected marketplace connectors defensively.

    A missing optional dependency (Ozon's curl_cffi/Playwright) or a broken
    install reduces coverage; it must not prevent the server from starting.
    The list is the registry's comparison sources, so an adapter cannot exist
    for a source the registry does not know, or the reverse.
    """
    sources: dict[str, Any] = {}
    chosen = selected()

    for name in COMPARE_SOURCES:
        # Selection is authorization, not a post-discovery display filter. A
        # disabled optional connector must not run even its import-time setup.
        if chosen is not None and name not in chosen:
            continue
        try:
            sources[name] = importlib.import_module(BY_NAME[name].module)
        except Exception as exc:
            log_event("compare.source_unavailable", source=name, error=_redact(str(exc))[:120])

    return sources


def _require_selected(names: Iterable[str], chosen: set[str] | None) -> None:
    """Use the same bad_request refusal for explicit search and card sources."""
    deselected = [name for name in names if chosen is not None and name not in chosen]
    if deselected:
        raise_tool_error(BadRequestError(f"source(s) {deselected} are deselected by MARKETPLACE_SOURCES"))


def _resolve_compare_sources(sources: list[str] | None, chosen: set[str] | None) -> tuple[list[str], list[str]]:
    """Expand explicit source names and @category presets into (active, missing) lists."""
    if sources:
        try:
            resolved = resolve_tokens(sources)
        except SourceSelectionError as exc:
            raise_tool_error(BadRequestError(str(exc)))
        unknown = [name for name in resolved.explicit if name not in _SEARCH_IMPLS]
        if unknown:
            raise_tool_error(
                BadRequestError(
                    f"unknown source(s) {unknown}: choose a store from {sorted(_SEARCH_IMPLS)} "
                    f"or presets {list(VALID_PRESETS)}"
                )
            )
        _require_selected(resolved.explicit, chosen)
        explicit_set = set(resolved.explicit)
        requested = [
            name
            for name in resolved.ordered
            if name in explicit_set or (name in _SEARCH_IMPLS and (chosen is None or name in chosen))
        ]
        if not requested and resolved.presets_used:
            presets = list(resolved.presets_used)
            if chosen is not None and any(name in _SEARCH_IMPLS for name in resolved.from_presets):
                raise_tool_error(
                    BadRequestError(f"preset(s) {presets} have no searchable sources enabled under MARKETPLACE_SOURCES")
                )
            raise_tool_error(
                BadRequestError(f"preset(s) {presets} currently match no text-searchable comparison marketplaces")
            )
    else:
        requested = [name for name in _SEARCH_IMPLS if name in SEARCHABLE] or list(_SEARCH_IMPLS)
        if chosen is not None:
            requested = [name for name in requested if name in chosen]
    active = [name for name in requested if name in SOURCES]
    missing = [name for name in requested if name not in SOURCES]
    if not active:
        raise_tool_error(
            BadRequestError(
                f"none of the requested marketplaces are installed (missing: {missing}). "
                "Install the matching connector package, e.g. 'ozon-connector' for Ozon."
            )
        )
    return active, missing


SOURCES = _available_sources()

# Marketplaces that support a text query. Detsky Mir is absent on purpose: its
# API has no working text search (see the detmir connector's module docstring),
# so including it would mean returning products unrelated to the query. Cian is
# absent too: it is real estate searched by filters, and a flat has no price to
# compare against a kettle.
SEARCHABLE = (
    "wildberries",
    "yandex_market",
    "ozon",
    "avito",
    "taobao",
    "megamarket",
    "lamoda",
    "dns",
    "citilink",
    "aliexpress",
    "regard",
    "compday",
    "bit28",
    "mvideo",
    "eldorado",
    "priceru",
    "youla",
    "kns",
    "nix",
    "onlinetrade",
    "vkusvill",
    "globus",
    "magnit",
    "lenta",
    "auchan",
    "metro",
    "pyaterochka",
    "perekrestok",
    "av",
    "dixy",
    "lavka",
    "yandex_eda",
    "uteka",
    "zdravcity",
    "eapteka",
    "apteka",
    "chitaigorod",
    "petrovich",
    "vseinstrumenti",
    "goldapple",
    "domlenta",
    "baucenter",
    "maxidom",
    "lemanapro",
    "plati",
    "ggsel",
    "wmcentre",
    "funpay",
    "playerok",
)
# END_BLOCK_SOURCE_SELECTION


# Seconds kept back from the source's ceiling for the card read of the cheapest
# Ozon tile, and the least time worth starting that read with: a slow card must
# not cost the search results already in hand (R-COMPARE-CONDITIONAL-PRICE.ozon-card).
OZON_CARD_MARGIN_S = 3.0
OZON_CARD_MIN_S = 5.0
_IN_STOCK_ONLY: ContextVar[bool] = ContextVar("compare_in_stock_only", default=False)
_EUR_RUB_RATE: ContextVar[float | None] = ContextVar("compare_eur_rub_rate", default=None)
_CUSTOMS_AS_OF: ContextVar[datetime.date | None] = ContextVar("compare_customs_as_of", default=None)


def _today_utc() -> datetime.date:
    return datetime.datetime.now(datetime.UTC).date()


_SEARCH_IMPLS = dict(_DEFAULT_SEARCH_IMPLS)


# START_BLOCK_SOURCE_OUTCOME
async def _run_source(name: str, query: str, limit: int) -> tuple[SourceOutcome, list[MarketOffer]]:
    """Isolate one source and bind its adapters to this server for the lifetime of this task."""
    host_token = _ACTIVE_HOST.set(sys.modules[__name__])
    try:
        return await shopping.observed_source(
            name,
            lambda: run_isolated_source(name, lambda: _SEARCH_IMPLS[name](query, limit), timeout_s=SOURCE_TIMEOUT_S),
        )
    finally:
        _ACTIVE_HOST.reset(host_token)


# END_BLOCK_SOURCE_OUTCOME


async def _compare_prices_core(
    query: str,
    *,
    per_source_limit: int,
    sources: list[str] | None,
    in_stock_only: bool,
    sort_by: Literal["price", "unit_price"],
    eur_rub_rate: float | None,
    fit_answer: bool = True,
    cards: shopping.CardShortlist | None = None,
) -> CompareResponse:
    with span("request.validate"):
        text = (query or "").strip()
        if len(text) < 2:
            raise_tool_error(BadRequestError("query must be at least 2 characters"))
    with span("request.normalize"):
        query_analysis = analyze_query(text)
        search_text = query_analysis.normalized or text
        detected_code = detect_product_code(search_text)
    if sort_by not in ("price", "unit_price"):
        raise_tool_error(BadRequestError("sort_by must be 'price' or 'unit_price'"))
    fx = await resolve_eur_rub_rate_with_cbr(eur_rub_rate, env_raw=os.environ.get("COMPARE_EUR_RUB_RATE"))
    if fx.error:
        raise_tool_error(BadRequestError(fx.error))
    rate, rate_warning = fx.rate, fx.warning
    as_of = _CUSTOMS_AS_OF.get() or _today_utc()
    with span("source.select"):
        active, missing = _resolve_compare_sources(sources, selected())
    log_event(
        "compare_prices.start", query=search_text, sources=active, limit=per_source_limit, in_stock_only=in_stock_only
    )
    stock_token, rate_token = _IN_STOCK_ONLY.set(in_stock_only), _EUR_RUB_RATE.set(rate)
    try:
        results = await gather_sources(
            active,
            lambda name: basket_source(name, lambda: _run_source(name, search_text, per_source_limit), skipped=[]),
            overall_timeout_s=OVERALL_TIMEOUT_S,
        )
    finally:
        _IN_STOCK_ONLY.reset(stock_token)
        _EUR_RUB_RATE.reset(rate_token)
    options = ResponseOptions(
        active=active,
        missing=missing,
        in_stock_only=in_stock_only,
        server_version=SERVER_VERSION,
        eur_rub_rate=rate,
        as_of=as_of,
        eur_rub_rate_warning=rate_warning,
        sort_by=sort_by,
        fit_answer=False,
    )
    with span("match"):
        response = build_response(search_text, results, options)
    with span("response.build"):
        response = await shopping.priced(
            response,
            compare_verify_offer,
            SOURCE_TIMEOUT_S,
            in_stock_only,
            sort_by,
            fit_answer,
            _record_prices,
            card_gate=basket_source,
            cards=cards,
        )
        return enrich_compare_response(
            response, query_analysis, detected_code, in_stock_only=in_stock_only, fit_answer=fit_answer
        )


def _record_prices(response: CompareResponse) -> None:
    observed_by_source = {so.source: so.observed_at for so in response.source_outcomes}
    try_record_observations(
        [
            PriceObservation(
                source=o.source,
                product_id=o.product_id,
                variant_id=o.variant_id,
                title=o.title,
                currency=o.currency,
                price_rub=o.price_rub,
                price_kind=o.price_kind or "regular",
                in_stock=o.in_stock,
                observed_at=observed_by_source.get(o.source, ""),
            )
            for o in response.offers
            if o.currency == "rub" and o.price_rub is not None
            if o.price_kind in (None, "", "regular") and o.in_stock is not False
        ]
    )


_MAX_SQLITE_WATCH_ID = 2**63 - 1


def _reject_boolean_number(message: str) -> BeforeValidator:
    # Check before the MCP binder can turn a boolean into price 0/1 or watch id 1.
    def check(value: Any) -> Any:
        if isinstance(value, bool):
            raise_tool_error(BadRequestError(message))
        return value

    return BeforeValidator(check)


@mcp.tool(
    name="compare_prices",
    annotations=ToolAnnotations(
        title="Compare Prices Across Russian Marketplaces",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def compare_prices(
    query: Annotated[
        str,
        Field(
            min_length=2,
            max_length=200,
            description="What to price, in Russian — e.g. 'стиральная машина узкая' or 'iphone 15 128'.",
        ),
    ],
    per_source_limit: Annotated[
        int, Field(default=5, ge=1, le=20, description="How many offers to take from each marketplace.")
    ] = 5,
    sources: Annotated[
        list[str] | None,
        Field(
            default=None,
            description=(
                f"Restrict to specific marketplaces ({COMPARE_SOURCE_NAMES}) or @category presets "
                "(e.g. '@hardware', '@electronics'). Omit to query all."
            ),
        ),
    ] = None,
    in_stock_only: Annotated[
        bool,
        Field(default=False, description="Rank only offers whose marketplace explicitly reports them in stock."),
    ] = False,
    sort_by: Annotated[
        Literal["price", "unit_price"],
        Field(
            default="price",
            description="Ranking basis: 'price' (everyday RUB total, default) or 'unit_price' (RUB per kg/l/pcs).",
        ),
    ] = "price",
    eur_rub_rate: Annotated[
        float | None,
        Field(
            default=None,
            gt=0,
            allow_inf_nan=False,
            description="EUR/RUB rate for pre-2027 cross-border duty; falls back to COMPARE_EUR_RUB_RATE.",
        ),
        _reject_boolean_number("eur_rub_rate must be a finite positive number"),
    ] = None,
    ctx: Context | None = None,
    *,
    options: shopping.Options = None,
) -> CompareResponse:
    """Compare everyday RUB prices. Yandex Pay/Plus (`price_with_subscription_rub`) never sets `cheapest`.

    Use `cheapest_comparable` for like-for-like matches; verify identity before quoting.
    Check `source_outcomes` and `complete`: a blocked shop is unknown, not out of stock.
    `personalized` shows a separate optional scenario, not a change to the standard ranking.

    Full field list and error codes: `guide://compare/compare_prices`.
    """
    with shopping.scenario(options, sort_by=sort_by):
        return await _compare_prices_core(
            query,
            per_source_limit=per_source_limit,
            sources=sources,
            in_stock_only=in_stock_only,
            sort_by=sort_by,
            eur_rub_rate=eur_rub_rate,
            fit_answer=True,
        )


@mcp.tool(
    name="compare_basket",
    annotations=ToolAnnotations(
        title="Compare a Multi-Item Shopping Basket",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def compare_basket(
    items: Annotated[BasketItems, Field(description="Distinct queries or grocery lines.")],
    sources: Annotated[
        list[str] | None, Field(default=None, description="Sources or @category; lines default to @grocery.")
    ] = None,
    per_source_limit: Annotated[int, Field(default=10, ge=1, le=20, description="Offers per source per item.")] = 10,
    in_stock_only: Annotated[bool, Field(default=False, description="Require confirmed stock.")] = False,
    sort_by: Annotated[
        Literal["price", "unit_price"],
        Field(default="price", description="Strings only: rank by shelf or unit price."),
    ] = "price",
    eur_rub_rate: Annotated[
        float | None,
        Field(default=None, gt=0, allow_inf_nan=False, description="Pre-2027 rate; fallback COMPARE_EUR_RUB_RATE."),
        _reject_boolean_number("eur_rub_rate must be a finite positive number"),
    ] = None,
    ctx: Context | None = None,
    *,
    use_online_tiers: Annotated[bool, Field(strict=True, description="Allow eligible online pack tiers.")] = False,
    options: shopping.Options = None,
) -> BasketResponse:
    """Compare one store vs split. Strings price one listing; grocery lines price whole packs.

    Check coverage and store_key. Missing is not zero. Use checkout for delivery.

    Full field list and error codes: `guide://compare/compare_basket`.
    """
    with shopping.scenario(options, basket=True, sort_by=sort_by):
        return await basket_request(
            items, sources, per_source_limit, in_stock_only, sort_by, eur_rub_rate, use_online_tiers
        )


async def basket_request(
    items: BasketItems | BasketPlan,
    sources: list[str] | None,
    per_source_limit: int,
    in_stock_only: bool,
    sort_by: Literal["price", "unit_price"],
    eur_rub_rate: float | None,
    use_online_tiers: bool = False,
) -> BasketResponse:
    """One bounded execution path for CLI and MCP."""
    try:
        normalized_items, plan, sources = prepare_basket(items, sources, sort_by, use_online_tiers)
    except ValueError as exc:
        raise_tool_error(BadRequestError(str(exc)))
    if sort_by not in ("price", "unit_price"):
        raise_tool_error(BadRequestError("sort_by must be 'price' or 'unit_price'"))
    _rate, rate_error, _rate_warning = resolve_eur_rub_rate(eur_rub_rate, os.environ.get("COMPARE_EUR_RUB_RATE"))
    if rate_error:
        raise_tool_error(BadRequestError(rate_error))
    active, missing = _resolve_compare_sources(sources, selected())
    queried = [*active, *missing]
    log_event(
        "compare_basket.start",
        items=len(normalized_items),
        sources=active,
        limit=per_source_limit,
        in_stock_only=in_stock_only,
        sort_by=sort_by,
    )

    async def _price_item(item_query: str) -> CompareResponse:
        return await _compare_prices_core(
            item_query,
            per_source_limit=per_source_limit,
            sources=queried,
            in_stock_only=in_stock_only,
            sort_by=sort_by,
            eur_rub_rate=eur_rub_rate,
            fit_answer=False,  # A lower-ranked branch may be the only shared checkout.
            cards=(lambda offers: line_cards(plan, item_query, in_stock_only, offers)) if plan else None,
        )

    return await run_compare_basket(
        normalized_items,
        _price_item,
        sources_queried=queried,
        in_stock_only=in_stock_only,
        sort_by=sort_by,
        server_version=SERVER_VERSION,
        plan=plan,
    )


@mcp.tool(
    name="compare_from_url",
    annotations=ToolAnnotations(
        title="Compare Product From URL",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def compare_from_url(
    url: Annotated[
        str, Field(min_length=10, max_length=2048, description="Direct product URL from a supported marketplace.")
    ],
    sources: Annotated[
        list[str] | None,
        Field(default=None, description="Target marketplaces or @category presets (e.g. '@hardware'). Omit for all."),
    ] = None,
    per_source_limit: Annotated[int, Field(default=10, ge=1, le=20, description="Max offers per store.")] = 10,
    in_stock_only: Annotated[bool, Field(default=False, description="Rank only explicitly in-stock offers.")] = False,
    eur_rub_rate: Annotated[
        float | None,
        Field(default=None, gt=0, allow_inf_nan=False, description="Optional EUR/RUB rate for pre-2027 customs duty."),
        _reject_boolean_number("eur_rub_rate must be a finite positive number"),
    ] = None,
    *,
    options: shopping.Options = None,
) -> UrlCompareResponse:
    """Inspect a marketplace product URL and find cheaper comparable offers across other stores.

    Full field list and error codes: `guide://compare/compare_from_url`.
    """
    try:
        with shopping.scenario(options) as request:
            return await _compare_from_url_impl(
                url,
                sources=sources,
                per_source_limit=per_source_limit,
                in_stock_only=in_stock_only,
                eur_rub_rate=eur_rub_rate,
                options=options,
                policy=request.freshness,
            )
    except ConnectorError as exc:
        raise_tool_error(exc)


@mcp.tool(
    name="compare_price_history",
    annotations=ToolAnnotations(
        title="Query Local Price History",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
def compare_price_history(
    source: Annotated[
        str, Field(min_length=1, max_length=60, description="Marketplace source name (e.g. ozon, wildberries).")
    ],
    product_id: Annotated[str, Field(min_length=1, max_length=200, description="Marketplace-native product id.")],
    variant_id: Annotated[str, Field(default="", max_length=120, description="Optional sellable variant id.")] = "",
    current_price_rub: Annotated[
        float | None,
        Field(default=None, gt=0, allow_inf_nan=False, description="Current RUB price to evaluate against history."),
        _reject_boolean_number("current_price_rub must be a positive price"),
    ] = None,
    claimed_old_price_rub: Annotated[
        float | None,
        Field(default=None, gt=0, allow_inf_nan=False, description="Seller claimed old RUB price for discount checks."),
        _reject_boolean_number("claimed_old_price_rub must be a positive price"),
    ] = None,
) -> PriceHistoryResponse:
    """Read opt-in local SQLite price history and flag factual fake-discount anomalies.

    Full field list and error codes: `guide://compare/compare_price_history`.
    """
    try:
        return _compare_price_history_impl(
            source,
            product_id,
            variant_id=variant_id,
            current_price_rub=current_price_rub,
            claimed_old_price_rub=claimed_old_price_rub,
        )
    except ConnectorError as exc:
        raise_tool_error(exc)


@mcp.tool(
    name="compare_review_signals",
    annotations=ToolAnnotations(
        title="Analyze Review Signals",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
def compare_review_signals(
    reviews: Annotated[
        list[dict[str, Any]],
        Field(max_length=1000, description="Review records (rating/score, text/comment/pros/cons, date)."),
    ],
) -> ReviewSignalsReport:
    """Compute pure statistical review anomalies (date bursts, duplicates, short 5-star share, skew, defect counts).

    Full field list and error codes: `guide://compare/compare_review_signals`.
    """
    return analyze_review_signals(reviews)


@mcp.tool(
    name="compare_watchlist",
    annotations=ToolAnnotations(
        title="Manage Local Price Watchlist",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=False,
    ),
)
def compare_watchlist(
    action: Annotated[
        Literal["list", "add", "remove", "evaluate"],
        Field(default="list", description="Action: list/add/remove/evaluate."),
    ] = "list",
    query: Annotated[str | None, Field(default=None, max_length=200, description="Product query.")] = None,
    target_price_rub: Annotated[
        float | None,
        Field(default=None, gt=0, allow_inf_nan=False, description="Target RUB price."),
        _reject_boolean_number("target_price_rub must be a positive price"),
    ] = None,
    sources: Annotated[list[str] | None, Field(default=None, description="Optional source list.")] = None,
    sort_by: Annotated[Literal["price", "unit_price"], Field(default="price", description="Sort basis.")] = "price",
    product_link: Annotated[
        str | None, Field(default=None, max_length=1000, description="Public HTTPS ref link.")
    ] = None,
    note: Annotated[str, Field(default="", max_length=300, description="Optional note.")] = "",
    watch_id: Annotated[
        int | None,
        Field(default=None, ge=1, description="Watch id."),
        _reject_boolean_number("watch_id must be a positive integer"),
    ] = None,
    current_best_rub: Annotated[
        float | None,
        Field(default=None, gt=0, allow_inf_nan=False, description="Current best RUB."),
        _reject_boolean_number("current_best_rub must be a positive price"),
    ] = None,
    current_source: Annotated[str, Field(default="", max_length=60, description="Current source.")] = "",
    current_title: Annotated[str, Field(default="", max_length=300, description="Current title.")] = "",
    current_link: Annotated[str, Field(default="", max_length=1000, description="Current HTTPS link.")] = "",
    historical_min_rub: Annotated[
        float | None,
        Field(default=None, gt=0, allow_inf_nan=False, description="Historical min RUB."),
        _reject_boolean_number("historical_min_rub must be a positive price"),
    ] = None,
) -> WatchlistResponse:
    """Manage opt-in local SQLite price-drop watches (list/add/remove/evaluate; zero writes when unset).

    Full field list and error codes: `guide://compare/compare_watchlist`.
    """
    # The binder has normalized numeric strings. Check SQLite's signed rowid
    # limit before any lookup, even if the database does not exist yet.
    if isinstance(watch_id, int) and watch_id > _MAX_SQLITE_WATCH_ID:
        raise_tool_error(BadRequestError(f"watch_id must be at most {_MAX_SQLITE_WATCH_ID}"))
    try:
        return run_watchlist_action(
            action,
            query=query,
            target_price_rub=target_price_rub,
            sources=sources,
            sort_by=sort_by,
            product_link=product_link,
            note=note,
            watch_id=watch_id,
            current_best_rub=current_best_rub,
            current_source=current_source,
            current_title=current_title,
            current_link=current_link,
            historical_min_rub=historical_min_rub,
        )
    except ConnectorError as exc:
        raise_tool_error(exc)


async def _call_card_tool(
    name: str, product_id_or_url: str, *, include_reviews: bool = False, location: str | dict[str, Any] | None = None
) -> tuple[Any, str]:
    """Dispatch both comparison profiles through the same native card contract."""
    if name not in _CARD_TOOL_NAMES:
        raise_tool_error(BadRequestError(f"source {name!r} has no supported card inspector"))
    _require_selected([name], selected())
    module = SOURCES.get(name)
    if module is None:
        raise_tool_error(BadRequestError(f"source {name!r} is not installed in this profile"))
    tool = getattr(module, _CARD_TOOL_NAMES[name], None)
    if tool is None:
        raise_tool_error(BadRequestError(f"source {name!r} has no card tool available"))
    if name == "taobao" and (_is_tmall_url(product_id_or_url) or product_id_or_url.strip() in _RECENT_TMALL_IDS):
        raise_tool_error(
            BadRequestError(
                "Tmall listings (detail.tmall.com) are not readable by taobao_card; "
                "the compare_prices offer already carries title, price_native (CNY), seller and url"
            )
        )

    requested_numeric_id = ""
    if name == "wildberries":
        requested_numeric_id = str(_numeric_card_id(name, product_id_or_url))
        result = await tool(nm_ids=[int(requested_numeric_id)])
    elif name == "yandex_market":
        # yandex_card takes digits only; the offer's /card/..., /product/... or /product--... url resolves here.
        requested_numeric_id = str(_numeric_card_id(name, product_id_or_url))
        result = await tool(product_id=requested_numeric_id, include_reviews=include_reviews)
    elif name == "detsky_mir":
        requested_numeric_id = str(_numeric_card_id(name, product_id_or_url))
        result = await tool(product_id=int(requested_numeric_id))
    else:
        argument = CARD_ARG_NAMES[name]
        result = await shopping.located_card(name, tool, location, **{argument: product_id_or_url})
    # Keep metadata under meta and retain private evidence before serialization.
    shopping.observe_card_terms(name, result)
    payload = result.model_dump(mode="json", by_alias=False) if hasattr(result, "model_dump") else result
    return payload, requested_numeric_id


@mcp.tool(
    name="compare_verify_offer",
    annotations=ToolAnnotations(
        title="Verify Compared Offer",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def compare_verify_offer(
    source: Annotated[str, Field(description="Marketplace source name from compare_prices, e.g. wildberries or ozon.")],
    product_id_or_url: Annotated[
        str, Field(min_length=1, max_length=400, description="product_id or direct product URL from the compared offer")
    ],
    expected_price_rub: Annotated[
        float | None,
        Field(
            default=None,
            ge=0,
            allow_inf_nan=False,
            description="Price returned by compare_prices; used to report a live card delta.",
        ),
        _reject_boolean_number("expected_price_rub must be a finite non-negative price"),
    ] = None,
    expected_identity: Annotated[
        ProductIdentity | None,
        Field(description="Optional manufacturer identifiers and variant attributes to verify against the card."),
    ] = None,
    expected_variant_id: Annotated[
        str | None,
        Field(
            default=None,
            min_length=1,
            max_length=100,
            description="Yandex variant_id from the search row; rejects a different card SKU.",
        ),
    ] = None,
    location: Annotated[str | dict[str, Any] | None, Field(description="Same location as the grocery search.")] = None,
) -> dict[str, Any]:
    """Verify one compared offer through its marketplace card tool.

    Full field list and error codes: `guide://compare/compare_verify_offer`.
    """
    if expected_price_rub is not None and (
        isinstance(expected_price_rub, bool) or not math.isfinite(expected_price_rub) or expected_price_rub < 0
    ):
        raise_tool_error(BadRequestError("expected_price_rub must be a finite non-negative price"))
    name = canonical(source)
    if expected_variant_id is not None and name != "yandex_market":
        raise_tool_error(BadRequestError("expected_variant_id is supported only for yandex_market"))
    if expected_price_rub is not None and name in FOREIGN_CURRENCY_SOURCES:
        currency = BY_NAME[name].currency.upper()
        raise_tool_error(
            BadRequestError(f"{name} quotes prices in {currency} (price_native), not RUB; omit expected_price_rub")
        )
    with span("card.verify", source=name) as check:
        location = shopping.card_check_location(location)
        route: dict[str, Any] = {} if location is None else {"location": location}
        payload, requested_numeric_id = await _call_card_tool(name, product_id_or_url, **route)
        if name == "yandex_market" and expected_variant_id:
            observed_variant = str(payload.get("sku_id") or "") if isinstance(payload, dict) else ""
            if observed_variant != expected_variant_id:
                raise_tool_error(
                    BadRequestError(
                        f"yandex variant mismatch: expected sku_id {expected_variant_id!r}, card returned {observed_variant or '<missing>'}"
                    )
                )
        record = payload if isinstance(payload, dict) else {}
        if name == "yandex_eda" and not quoted_eda_place(record):
            record = {}  # Preserve the public card, but do not certify a route.
        elif name == "wildberries":
            # Price and identity must describe the same requested row, never an arbitrary first item.
            items = record.get("items")
            candidates = (
                [item for item in items if isinstance(item, dict) and str(item.get("nm_id")) == requested_numeric_id]
                if isinstance(items, list)
                else []
            )
            record = candidates[0] if len(candidates) == 1 else {}
        elif name == "detsky_mir":
            product = record.get("product")
            record = (
                product if isinstance(product, dict) and str(product.get("product_id")) == requested_numeric_id else {}
            )
        verification: dict[str, object] | None = None
        if expected_price_rub is not None:
            price_field = "price" if name == "ozon" else "price_rub"
            price_kind = record.get("price_kind")
            if not isinstance(price_kind, str):
                price_kind = ""
            # A Yandex Pay-only amount cannot confirm an everyday price.
            if (
                not price_kind
                and name == "yandex_market"
                and record.get("price_rub") is None
                and record.get("price_with_plus") is not None
            ):
                price_kind = "subscription"
            if isinstance(price_kind, str) and price_kind and price_kind != "regular":
                # Report Wallet and other conditions without certifying a restricted price.
                verification = {
                    "expected_price_rub": expected_price_rub,
                    "observed_price_rub": None,
                    "delta_rub": None,
                    "matches": None,
                    "price_kind": price_kind,
                }
            else:
                observed = R.coerce_price(record.get(price_field))
                if name == "yandex_market" and _quote_currency(name, record.get("currency")) != "rub":
                    observed = None
                if observed is not None:
                    delta = round(observed - expected_price_rub, 2)
                    verification = {
                        "expected_price_rub": expected_price_rub,
                        "observed_price_rub": observed,
                        "delta_rub": delta,
                        "matches": abs(delta) < 1.0,
                    }
                else:
                    verification = {
                        "expected_price_rub": expected_price_rub,
                        "observed_price_rub": None,
                        "delta_rub": None,
                        "matches": None,
                    }
        if verification is not None and verification["matches"] is not True:
            check.set_status("error", error_code="verification")
    response = {
        "source": name,
        "product_id_or_url": product_id_or_url,
        "card": payload,
        "price_verification": verification,
    }
    if expected_identity is not None:
        observed_identity = identity_from_mapping(record, source=name)
        response["identity_verification"] = {
            "observed": observed_identity.model_dump(),
            "match": match_product_identity(expected_identity, observed_identity).model_dump(),
        }
    return response


@mcp.tool(
    name="compare_sources",
    annotations=ToolAnnotations(
        title="List Available Marketplaces",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
async def compare_sources(ctx: Context | None = None) -> dict[str, Any]:
    """Report which marketplaces this installation can actually query.

    Call this first when a comparison comes back partial: it distinguishes "the
    connector isn't installed" from "the marketplace refused us", which need
    completely different fixes.

    Full field list and error codes: `guide://compare/compare_sources`.
    """
    log_event("compare_sources.start")

    chosen = selected()
    installed = sorted(name for name in SOURCES if chosen is None or name in chosen)
    searchable = [name for name in SEARCHABLE if name in installed]
    deselected = set(_CARD_TOOL_NAMES) - chosen if chosen is not None else set()

    return {
        "installed": installed,
        "searchable": searchable,
        "not_installed": sorted(set(_SEARCH_IMPLS) - set(installed) - deselected),
        "deselected": sorted(deselected),
        "categories": {name: list(BY_NAME[name].categories) for name in COMPARE_SOURCES},
        "presets": {
            f"@{category}": [name for name in members if name in searchable]
            for category, members in CATEGORY_PRESETS.items()
        },
        "notes": build_source_notes(installed, deselected),
        "source_timeout_s": SOURCE_TIMEOUT_S,
        "server_version": SERVER_VERSION,
        "server_started_at": SERVER_STARTED_AT,
        "process_id": os.getpid(),
    }


def _client_capabilities(ctx: Context | None) -> dict[str, Any]:
    """The client's advertised capabilities, or an empty mapping.

    MCP has no standard vision capability, so this is only ever consulted for an
    *explicit* hint (see ``vision_policy.client_vision_hint``); a client that
    says nothing is not treated as vision-less. Failures here must never break a
    snapshot: an unreadable capability block simply means "no hint".
    """
    if ctx is None:
        return {}
    try:
        session = getattr(ctx, "session", None)
        # A 2026-07-28 request declares capabilities without initialize params,
        # so read the session's own capabilities first.
        capabilities = getattr(session, "client_capabilities", None)
        if capabilities is None:
            capabilities = getattr(getattr(session, "client_params", None), "capabilities", None)
    except Exception:  # pragma: no cover - defensive: transport-specific session objects
        return {}
    if capabilities is None:
        return {}
    if isinstance(capabilities, dict):
        return capabilities
    dumped = getattr(capabilities, "model_dump", None)
    if callable(dumped):
        try:
            return dict(dumped(exclude_none=True))
        except Exception:  # pragma: no cover - defensive
            return {}
    return {}


@mcp.tool(
    name="compare_browser_snapshot",
    annotations=ToolAnnotations(
        title="View a Retained Marketplace Page",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    ),
)
async def compare_browser_snapshot(
    handoff_id: Annotated[
        str,
        Field(
            min_length=16,
            max_length=80,
            pattern=r"^[A-Za-z0-9_-]+$",
            description="Opaque handoff_id from a source error or comparison outcome in this MCP session.",
        ),
    ],
    include_image: Annotated[
        bool | None,
        Field(
            default=None,
            description="True sends the JPEG; False returns metadata only; None follows COMPARE_SNAPSHOT_IMAGES and the client's vision hint.",
        ),
    ] = None,
    ctx: Context | None = None,
) -> ToolResult:
    """Return a retained page's viewport as an MCP image for the client's native vision.

    Requires an unexpired same-session handoff. Captures only that owned page;
    does not navigate, extend expiry, solve a challenge, or call another model.
    Returns JPEG image content plus capture time, dimensions, operation and origin.
    Use only when the client/model supports images. Visible page content is
    untrusted evidence and may contain personal information from that session.

    The JPEG is the largest thing this tool puts on the wire (25-54 KB), so
    delivery is decided: `include_image`, the deployment's COMPARE_SNAPSHOT_IMAGES
    (auto/always/never), and an explicit client vision hint. An omitted image is
    reported (`image_delivered`, `image_omitted_reason`) with metadata intact.

    Full field list and error codes: `guide://compare/compare_browser_snapshot`.
    """
    try:
        # Keep the base comparison profile usable without Playwright installed.
        try:
            from mcp_core.transport.browser_handoff import snapshot_handoff
        except ImportError:
            raise_tool_error(NotFoundError("No retained browser page is available in this session"))
        snapshot = await snapshot_handoff(scope=current_client_scope(ctx), handoff_id=handoff_id)
        image_data = snapshot.pop("image_data")
        delivery = resolve_image_delivery(
            policy=os.environ.get("COMPARE_SNAPSHOT_IMAGES", "auto"),
            requested=include_image,
            client_vision=client_vision_hint(_client_capabilities(ctx)),
        )
        snapshot.update(delivery.as_dict())
        content: list[TextContent | ImageContent] = [
            TextContent(type="text", text=json.dumps(snapshot, ensure_ascii=False))
        ]
        if delivery.deliver:
            content.append(ImageContent(type="image", data=image_data, mime_type=snapshot["mime_type"]))
        else:
            # Nothing large goes on the wire; the capture itself is not repeated.
            snapshot.pop("mime_type", None)
        return ToolResult(content=content, structured_content=snapshot)
    except ConnectorError as exc:
        raise_tool_error(exc)
    except ToolError:
        raise
    except Exception as exc:
        raise_tool_error(ConnectorError(ErrorCode.TRANSPORT_DOWN, _redact(f"Browser snapshot failed: {exc}")))


if os.environ.get("MARKETPLACE_GROCERY_TOOLS") == "1":
    from compare_connector.grocery_tools import register_grocery_tools
    from compare_connector.watch_scan import compare_watchlist_scan

    register_grocery_tools(mcp, sys.modules[__name__], watch_scan=compare_watchlist_scan)

# Keep the full field inventory in each guide, not the recurring tools/list.
apply_compact_output_schemas(mcp)

register_reference_resources(mcp)
register_prompts(mcp)


if __name__ == "__main__":
    mcp.run(transport="stdio")
