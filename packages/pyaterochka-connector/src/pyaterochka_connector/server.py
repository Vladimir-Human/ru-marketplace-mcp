"""Pyaterochka (5ka.ru) MCP connector.

Pyaterochka gates both ``5ka.ru`` and ``5d.5ka.ru`` behind ServicePipe's
JavaScript challenge loader and ``/xpvnsulc/`` verification: anonymous HTTPS
requests receive a ~1.8 KB ServicePipe loader shell (``x-sp-crid``) on
``5ka.ru`` and HTTP 403 on ``5d.5ka.ru``. Inside the operator's Chrome over
CDP, ``https://5ka.ru/search/?text=...`` and ``https://5ka.ru/product/--<plu>/``
render Next.js SSR ``#__NEXT_DATA__`` carrying the structured v2 catalog JSON.

Verified live 2026-12-04 on the owner's machine (warm Chrome CDP):
  * Search ``/search/?text=...`` embeds ``searchStore.result`` (v2 search JSON).
  * Cards ``/product/--<plu>/`` redirect to ``/product/<slug>--<plu>/`` and
    embed ``productStore.product`` (v2 card JSON); missing PLUs redirect to ``/404/``.
  * Multi-buy (``% от 3 шт``) and Х5 Клуб prices stay strictly separate from
    everyday single-unit ``price_rub``; per-100g / per-kg weighted units stay explicit.

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC.
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose read-only Pyaterochka search, cards and CLI-only tri-state selfcheck.
# SCOPE: Paced CDP or controlled public projections, per-grant cache admission, ServicePipe guards and FastMCP.
# DEPENDS: FastMCP; mcp_core providers/CDP/cache/errors/kit/logging/output_schema/pacing/redact/resilience/resources; parser; models_output; settings; shape_reference.
# LINKS: M-PYATEROCHKA; M-PYATEROCHKA-PARSER; M-KIT; M-PROVIDERS; M-COMPARE; M-MARKETPLACE; R-PYATEROCHKA-CONNECTOR; R-NO-FABRICATION; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; R-NAV-HOSTS.invariant.
# KEYWORDS: cache hit, rejected refresh, challenge receipt.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _polite_wait: Enforce this connector's live pacing floor via mcp_core.kit.polite_wait.
# _reject_servicepipe_wall: Evict only a cached wall; refuse both fresh and cached challenges.
# _catalog_read, _cdp_render: Preserve the actual read channel and scope the cache to its provider grant.
# _raise_nav_blocked: Map main-document HTTP 404/429/4xx/5xx blocks onto typed ToolErrors and host cooldowns.
# _validate_search_items: Validate parsed search items, gating no_prices_on_page on in-stock rows.
# pyaterochka_search: Render 5ka.ru search results, distinguish empty from drift, cache only healthy payloads.
# pyaterochka_card: Validate PLU/URL, render canonical /product/--<plu>/ card, cache only healthy cards.
# _probe_search / _probe_card / pyaterochka_selfcheck: Uncached tri-state CLI canary gated on shape and readable prices.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import datetime
from collections.abc import Hashable
from typing import Annotated, Any

from fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations
from mcp_core import resilience as R
from mcp_core.cache import TTLCache
from mcp_core.errors import (
    BadRequestError,
    ChallengeRequiredError,
    NotFoundError,
    ParserDriftError,
    RateLimitedError,
    ToolError,
    TransportDownError,
    raise_tool_error,
    raise_tool_error_from,
)
from mcp_core.kit import CatalogSnapshot, polite_wait, render_json
from mcp_core.logging import log_event
from mcp_core.output_schema import apply_compact_output_schemas
from mcp_core.pacing import Pacer, host_cooldowns
from mcp_core.redact import redact_error_text as _redact
from mcp_core.resources import register_reference_resources
from mcp_core.transport.chrome_cdp import NavBlocked
from mcp_core.transport.providers import catalog_cache_route
from pydantic import Field

from pyaterochka_connector import parser
from pyaterochka_connector.models_output import (
    MetaOut,
    PyaterochkaCardResponse,
    PyaterochkaSearchItemOut,
    PyaterochkaSearchResponse,
    PyaterochkaSelfcheckResponse,
)
from pyaterochka_connector.settings import get_settings
from pyaterochka_connector.shape_reference import (
    CARD_REQUIRED_KEYS,
    SEARCH_REQUIRED_KEYS,
    missing_required_paths,
)

# START_BLOCK_RUNTIME_STATE
_settings = get_settings()

SERVER_VERSION = "3.1.2"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

ALLOWED_HOSTS = parser.ALLOWED_HOSTS
PAGE_HOSTS = parser.PAGE_HOSTS
SITE_BASE = parser.SITE_BASE
SEARCH_URL = parser.SEARCH_URL
HOME_URL = parser.HOME_URL

MAX_BODY_BYTES = _settings.max_body_bytes
_min_gap = _settings.min_gap
_SELFCHECK_QUERY = "молоко 3.2%"
_COOLDOWN_HOST = "5ka.ru"

mcp = FastMCP(
    name="pyaterochka-connector",
    version=SERVER_VERSION,
    instructions=(
        "Pyaterochka (5ka.ru) grocery catalog: search and product cards over Chrome CDP "
        "(ServicePipe blocks anonymous HTTP). Everyday price_rub stays separate from "
        "conditional Х5 Клуб / multi-buy card_price_rub; missing or OOS prices are null, never 0. "
        "Full field lists and error codes: `guide://<source>/<tool>` and `marketplace://errors`."
    ),
)

_cache: TTLCache = TTLCache(ttl_s=_settings.cache_ttl, max_entries=128)
_pacer = Pacer(_min_gap)
_cdp_lock = asyncio.Lock()
# END_BLOCK_RUNTIME_STATE


# START_BLOCK_TRANSPORT_AND_GUARDS
async def _polite_wait() -> None:
    """Space 5ka.ru navigations out via ``_min_gap`` (kept as a module seam)."""
    await polite_wait(_pacer, _min_gap)


def _check_cooldown() -> None:
    """Fast-fail before CDP navigation when a shared 429 cooldown is active."""
    entry = host_cooldowns().active(_COOLDOWN_HOST)
    if entry is not None and entry.remaining_s > 0.0:
        raise_tool_error(RateLimitedError("pyaterochka", retry_after_s=round(entry.remaining_s, 1)))


def _mark_cdp_ok() -> None:
    """Recover pacer and clear host cooldown after a clean non-wall response."""
    _pacer.record_success()
    host_cooldowns().clear(_COOLDOWN_HOST)


def _validation_row(row: dict[str, Any]) -> dict[str, Any]:
    """Build a temporary validation copy (never mutates public output fields)."""
    copy_row = dict(row)
    copy_row["in_stock"] = row.get("is_available")
    if copy_row.get("price_rub") is None and copy_row.get("card_price_rub") is not None:
        copy_row["price_rub"] = copy_row["card_price_rub"]
    return copy_row


def _reject_servicepipe_wall(payload: dict[str, Any], *, cached_key: Hashable | None = None) -> None:
    """A refresh bypasses a healthy entry without invalidating it, even on a challenge."""
    if parser.is_servicepipe_wall(payload):
        if cached_key is not None:
            _cache.invalidate(cached_key)
        _pacer.record_refusal()
        raise_tool_error(
            ChallengeRequiredError(
                "Pyaterochka requires user action: open https://5ka.ru/ in the scraping-profile "
                "Chrome, pass the ServicePipe check, then retry.",
                provider="pyaterochka",
                challenge_type="servicepipe",
            )
        )


async def _cdp_render(url: str, extract_js: str, wait_ms: int, ctx: Context | None) -> dict[str, Any]:
    """Open ``url`` in the operator's Chrome over CDP and run ``extract_js``."""
    _ = ctx
    return await render_json(
        url,
        extract_js,
        wait_ms,
        lock=_cdp_lock,
        allowed_hosts=ALLOWED_HOSTS,
        wait=_polite_wait,
        max_body_bytes=MAX_BODY_BYTES,
        evaluate_timeout=_settings.timeout,
        wait_for_dom_parsed=True,
    )


def _raise_nav_blocked(exc: NavBlocked, *, allow_not_found: bool = False) -> None:
    """Map main-document HTTP block/refusal statuses onto typed ToolErrors."""
    if allow_not_found and exc.status == 404:
        raise_tool_error(NotFoundError("Pyaterochka product card not found (HTTP 404)."))
    if exc.status == 429:
        _pacer.record_refusal()
        host_cooldowns().record("5ka.ru", 60.0, reason="rate_limited", status_code=429)
        raise_tool_error(RateLimitedError("pyaterochka", retry_after_s=60.0))
    _pacer.record_refusal()
    raise_tool_error(
        TransportDownError(
            f"Pyaterochka navigation blocked (HTTP {exc.status}). Open https://5ka.ru/ in the "
            "scraping-profile Chrome, pass any ServicePipe check, then retry."
        )
    )


async def _catalog_read(
    url: str, ctx: Context | None, *, card: bool = False
) -> tuple[dict[str, Any], str, Hashable | None]:
    key, projected = catalog_cache_route("pyaterochka", url)
    cached = _cache.get(key) if key is not None else None
    if cached is not None:
        _reject_servicepipe_wall(cached, cached_key=key)
        return cached, "cache", key
    _check_cooldown()
    try:
        payload = await _cdp_render(url, parser.NEXT_DATA_EXTRACT_JS, wait_ms=8000, ctx=ctx)
    except NavBlocked as exc:
        _raise_nav_blocked(exc, allow_not_found=card)
        raise
    # Report what was actually read, not a preference or a payload field. A grant
    # or routing decision may have changed while waiting for the navigation slot.
    snapshot = isinstance(payload, CatalogSnapshot)
    if snapshot != projected or (key, projected) != catalog_cache_route("pyaterochka", url):
        key = None
    _reject_servicepipe_wall(payload)
    if not snapshot:
        _mark_cdp_ok()
    return payload, "snapshot" if snapshot else "cdp", key


def _validate_search_items(items: list[PyaterochkaSearchItemOut], raw_search: dict[str, Any]) -> list[str]:
    """Run shared item validation while gating ``no_prices_on_page`` on in-stock items."""
    all_dicts = [it.model_dump() for it in items]
    in_stock_dicts = [d for d in all_dicts if d.get("is_available") is not False]
    warnings: list[str] = R.validate_items(
        [_validation_row(d) for d in all_dicts], require_title=True, absent_price=None
    )
    if all_dicts and not in_stock_dicts:
        warnings.append("info:all_out_of_stock: all returned Pyaterochka items are currently out of stock")
    elif in_stock_dicts:
        has_any_price = any(
            d.get("price_rub") is not None or d.get("card_price_rub") is not None for d in in_stock_dicts
        )
        if not has_any_price:
            warnings.append("no_prices_on_page: none of the in-stock items carried a readable price")
        elif not any(d.get("price_rub") is not None for d in in_stock_dicts):
            warnings.append(
                "info:card_price_only: in-stock items expose only conditional X5 Club/promo prices; price_rub kept null"
            )
    drift = R.shape_drift_warning(raw_search, ((key,) for key in SEARCH_REQUIRED_KEYS), source="pyaterochka_search")
    if drift:
        warnings.append(drift)
    return R.bound_warnings(warnings)


# END_BLOCK_TRANSPORT_AND_GUARDS


# START_BLOCK_MCP_TOOLS
@mcp.tool(
    name="pyaterochka_search",
    annotations=ToolAnnotations(
        title="Pyaterochka Search",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def pyaterochka_search(
    query: Annotated[
        str,
        Field(min_length=1, max_length=200, description="Grocery search text, e.g. 'молоко 3.2%' or 'кофе молотый'"),
    ],
    limit: Annotated[
        int,
        Field(default=20, ge=1, le=50, description="Maximum items to return (1..50)."),
    ] = 20,
    ctx: Context | None = None,
) -> PyaterochkaSearchResponse:
    """Search Pyaterochka (5ka.ru) grocery catalog via Chrome CDP.

    price_rub is the everyday single-unit price (None when absent, OOS, or
    conditional-only — never 0). Multi-buy (% от N шт) and Х5 Клуб prices stay
    separate in card_price_rub; weighted items preserve explicit unit ('кг' or '100 г').

    Full field list and error codes: `guide://pyaterochka/pyaterochka_search`.
    """
    log_event("pyaterochka_search.start", query=query[:60], limit=limit)
    try:
        cleaned = query.strip()
        if not cleaned:
            raise_tool_error(BadRequestError("query must contain non-whitespace characters"))
        url = parser.build_search_url(cleaned)
        payload, tier, key = await _catalog_read(url, ctx)
        raw_search = payload.get("search_result")
        if payload.get("parse_error") is True or not isinstance(raw_search, dict):
            raise_tool_error(
                ParserDriftError(
                    "5ka.ru search page lacked #__NEXT_DATA__ searchStore.result without challenge evidence — "
                    "upstream shape may have moved"
                )
            )

        raw_products = raw_search.get("products")
        if not isinstance(raw_products, list):
            raise_tool_error(ParserDriftError("5ka.ru searchStore.result has no products list — upstream shape moved"))

        if not raw_products:
            result = PyaterochkaSearchResponse(query=cleaned, tier_used=tier, count=0, items=[])
            attached = R.attach_meta(
                result.model_dump(by_alias=True, exclude={"meta"}),
                ["info:no_results: Pyaterochka returned zero matches for this query"],
                source="pyaterochka_search",
            )
            result.meta = MetaOut(**attached["_meta"])
            if tier != "cache" and key is not None and result.meta.healthy:
                _cache.set(key, payload)
            return result

        items = parser.parse_search_products(raw_search, limit=limit)
        warnings = _validate_search_items(items, raw_search)
        result = PyaterochkaSearchResponse(query=cleaned, tier_used=tier, count=len(items), items=items)
        attached = R.attach_meta(
            result.model_dump(by_alias=True, exclude={"meta"}),
            warnings,
            source="pyaterochka_search",
        )
        result.meta = MetaOut(**attached["_meta"])
        # R-CACHE-VALIDATED: admit only validated healthy payloads.
        if tier != "cache" and key is not None and result.meta.healthy:
            _cache.set(key, payload)
        return result
    except ToolError:
        raise
    except Exception as exc:
        log_event("pyaterochka_search.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"pyaterochka_search failed: {exc}"))


@mcp.tool(
    name="pyaterochka_card",
    annotations=ToolAnnotations(
        title="Pyaterochka Product Card",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def pyaterochka_card(
    product_id_or_url: Annotated[
        str,
        Field(
            min_length=1,
            max_length=400,
            description="Pyaterochka positive numeric PLU (e.g. '4333821') or 5ka.ru /product/...--<plu>/ URL",
        ),
    ],
    ctx: Context | None = None,
) -> PyaterochkaCardResponse:
    """Fetch one Pyaterochka (5ka.ru) product card via Chrome CDP.

    price_rub is the everyday single-unit price (None when absent, OOS, or
    conditional-only — never 0). Multi-buy and Х5 Клуб prices stay in card_price_rub;
    weighted per-100g / per-kg units stay explicit in unit and is_weighted.

    Full field list and error codes: `guide://pyaterochka/pyaterochka_card`.
    """
    log_event("pyaterochka_card.start", input=product_id_or_url[:80])
    try:
        product_id = parser.extract_product_id(product_id_or_url)
        if product_id is None:
            raise_tool_error(
                BadRequestError(
                    f"could not extract a Pyaterochka PLU from {product_id_or_url!r}; "
                    "pass a positive 2..12-digit PLU (e.g. '4333821') or a 5ka.ru /product/...--<plu>/ URL"
                )
            )
        # Rebuild strictly from SITE_BASE + validated digits so caller input never steers Chrome.
        url = parser.build_card_url(product_id)
        payload, tier, key = await _catalog_read(url, ctx, card=True)
        if parser.is_card_not_found(payload):
            if key is not None:
                _cache.invalidate(key)
            raise_tool_error(NotFoundError(f"Pyaterochka product {product_id} was not found."))

        raw_product = payload.get("product")
        if payload.get("parse_error") is True or not isinstance(raw_product, dict):
            raise_tool_error(
                ParserDriftError(
                    "5ka.ru card page lacked #__NEXT_DATA__ productStore.product without 404 or challenge evidence"
                )
            )

        raw_page_url = payload.get("page_url")
        canonical = raw_page_url if isinstance(raw_page_url, str) and raw_page_url else url
        try:
            result, card_warnings = parser.parse_card_product(
                raw_product, requested_id=product_id, canonical_url=canonical, tier=tier
            )
        except ValueError as exc:
            raise_tool_error(ParserDriftError(str(exc)))
        if result.title is None and result.price_rub is None and result.card_price_rub is None:
            raise_tool_error(
                ParserDriftError("5ka.ru product card has neither title nor price — upstream shape may have moved")
            )

        card_dict = result.model_dump(by_alias=True, exclude={"meta"})
        drift = R.shape_drift_warning(raw_product, ((key,) for key in CARD_REQUIRED_KEYS), source="pyaterochka_card")
        all_warnings = [*R.validate_offer(_validation_row(card_dict)), *card_warnings]
        if drift:
            all_warnings.append(drift)
        attached = R.attach_meta(card_dict, R.bound_warnings(all_warnings), source="pyaterochka_card")
        result.meta = MetaOut(**attached["_meta"])
        if tier != "cache" and key is not None and result.meta.healthy:
            _cache.set(key, payload)
        return result
    except ToolError:
        raise
    except Exception as exc:
        log_event("pyaterochka_card.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"pyaterochka_card failed: {exc}"))


# END_BLOCK_MCP_TOOLS


# START_BLOCK_SELFCHECK
def _nav_blocked_reason(status: int | None) -> str:
    if status == 429:
        return "rate_limited"
    if status in (401, 403, 407, 503):
        return "blocked"
    if status == 404:
        return "baseline_gone"
    return "transport_down"


async def _probe_search(ctx: Context | None) -> tuple[dict[str, Any], str | None]:
    """Run uncached search canary and return ``(check_entry, live_plu_or_none)``."""
    baseline = "cdp-5ka-search-v2"
    url = parser.build_search_url(_SELFCHECK_QUERY)
    try:
        async with asyncio.timeout(90):
            payload = await _cdp_render(url, parser.NEXT_DATA_EXTRACT_JS, wait_ms=8000, ctx=ctx)
    except TimeoutError:
        return R.selfcheck_entry(
            "inconclusive", baseline=baseline, reason="timeout", notes=["render exceeded 90s"]
        ), None
    except NavBlocked as exc:
        return (
            R.selfcheck_entry(
                "inconclusive", baseline=baseline, reason=_nav_blocked_reason(exc.status), notes=[f"HTTP {exc.status}"]
            ),
            None,
        )
    except Exception as exc:
        return R.selfcheck_error_entry(exc, baseline=baseline), None

    if parser.is_servicepipe_wall(payload):
        return (
            R.selfcheck_entry(
                "inconclusive", baseline=baseline, reason="blocked", notes=["ServicePipe challenge on 5ka.ru"]
            ),
            None,
        )
    _mark_cdp_ok()
    raw_search = payload.get("search_result")
    if payload.get("parse_error") is True or not isinstance(raw_search, dict):
        return (
            R.selfcheck_entry("drift", baseline=baseline, reason="shape_drift", notes=["missing searchStore.result"]),
            None,
        )
    raw_products = raw_search.get("products")
    if not isinstance(raw_products, list):
        return R.selfcheck_entry(
            "drift", baseline=baseline, reason="shape_drift", notes=["products list missing"]
        ), None
    if not raw_products:
        return (
            R.selfcheck_entry(
                "inconclusive",
                baseline=baseline,
                reason="baseline_gone",
                notes=[f"canary query {_SELFCHECK_QUERY!r} returned zero products"],
            ),
            None,
        )

    missing = missing_required_paths(R.shape_signature(raw_search), SEARCH_REQUIRED_KEYS)
    if missing:
        return (
            R.selfcheck_entry(
                "drift", baseline=baseline, reason="shape_drift", notes=[f"missing keys: {', '.join(missing)}"]
            ),
            None,
        )

    items = parser.parse_search_products(raw_search, limit=20)
    in_stock = [it for it in items if it.is_available is not False]
    priced = [it for it in in_stock if it.price_rub is not None]
    if reason := R.price_gate(len(in_stock) or len(items), len(priced)):
        return (
            R.selfcheck_entry(
                "drift",
                baseline=baseline,
                reason=reason,
                priced=0,
                notes=["no in-stock item carried readable price_rub"],
            ),
            None,
        )

    warnings = _validate_search_items(items, raw_search)
    blocking = [w for w in warnings if not w.startswith("info:")]
    if blocking:
        return (
            R.selfcheck_entry(
                "drift", baseline=baseline, reason="parse_smoke_failed", priced=len(priced), notes=blocking[:4]
            ),
            None,
        )

    live_plu = next((it.product_id for it in priced if it.product_id), None)
    return (
        R.selfcheck_entry(
            "healthy", baseline=baseline, priced=len(priced), notes=[f"{len(items)} items parsed from searchStore"]
        ),
        live_plu,
    )


async def _probe_card(plu: str, ctx: Context | None) -> dict[str, Any]:
    """Run uncached card canary against a live PLU supplied by ``_probe_search``."""
    baseline = "cdp-5ka-card-v2"
    url = parser.build_card_url(plu)
    try:
        async with asyncio.timeout(90):
            payload = await _cdp_render(url, parser.NEXT_DATA_EXTRACT_JS, wait_ms=8000, ctx=ctx)
    except TimeoutError:
        return R.selfcheck_entry(
            "inconclusive", baseline=baseline, reason="timeout", notes=["card render exceeded 90s"]
        )
    except NavBlocked as exc:
        return R.selfcheck_entry(
            "inconclusive", baseline=baseline, reason=_nav_blocked_reason(exc.status), notes=[f"HTTP {exc.status}"]
        )
    except Exception as exc:
        return R.selfcheck_error_entry(exc, baseline=baseline)

    if parser.is_servicepipe_wall(payload):
        return R.selfcheck_entry(
            "inconclusive", baseline=baseline, reason="blocked", notes=["ServicePipe challenge on 5ka.ru card"]
        )
    _mark_cdp_ok()
    if parser.is_card_not_found(payload):
        return R.selfcheck_entry("inconclusive", baseline=baseline, reason="baseline_gone", notes=[f"PLU {plu} 404"])

    raw_product = payload.get("product")
    if payload.get("parse_error") is True or not isinstance(raw_product, dict):
        return R.selfcheck_entry(
            "drift", baseline=baseline, reason="shape_drift", notes=["missing productStore.product"]
        )

    missing = missing_required_paths(R.shape_signature(raw_product), CARD_REQUIRED_KEYS)
    if missing:
        return R.selfcheck_entry(
            "drift", baseline=baseline, reason="shape_drift", notes=[f"missing keys: {', '.join(missing)}"]
        )

    try:
        card, card_warnings = parser.parse_card_product(raw_product, requested_id=plu, canonical_url=url, tier="cdp")
    except ValueError as exc:
        return R.selfcheck_entry("drift", baseline=baseline, reason="parse_smoke_failed", notes=[str(exc)])
    if reason := R.price_gate(1, 1 if card.price_rub is not None else 0):
        return R.selfcheck_entry(
            "drift", baseline=baseline, reason=reason, priced=0, notes=["card has no everyday price"]
        )

    card_dict = card.model_dump(by_alias=True, exclude={"meta"})
    blocking = [w for w in [*R.validate_offer(_validation_row(card_dict)), *card_warnings] if not w.startswith("info:")]
    if blocking:
        return R.selfcheck_entry("drift", baseline=baseline, reason="parse_smoke_failed", priced=1, notes=blocking[:4])

    return R.selfcheck_entry("healthy", baseline=baseline, priced=1, notes=[f"PLU {plu} card parsed cleanly"])


# CLI-only drift canary: ``marketplace-mcp doctor`` imports and calls
# pyaterochka_selfcheck() directly. Deliberately NOT registered as an MCP tool.
async def pyaterochka_selfcheck(ctx: Context | None = None) -> PyaterochkaSelfcheckResponse:
    """Uncached tri-state structural canary for Pyaterochka (5ka.ru); not an MCP tool."""
    log_event("pyaterochka_selfcheck.start")
    try:
        search_check, live_plu = await _probe_search(ctx)
        checks: dict[str, dict[str, Any]] = {"search": search_check}
        if search_check.get("state") == "healthy" and live_plu:
            checks["card"] = await _probe_card(live_plu, ctx)
            required: tuple[str, ...] = ("search", "card")
        else:
            checks["card"] = R.selfcheck_entry(
                "inconclusive",
                baseline="cdp-5ka-card-v2",
                reason="skipped",
                notes=["skipped because search canary did not supply a healthy live PLU"],
            )
            required = ("search",)
        result_dict = R.selfcheck_result(
            "pyaterochka",
            checks,
            required=required,
            server_version=SERVER_VERSION,
            server_started_at=SERVER_STARTED_AT,
            process_id=None,
        )
        result = PyaterochkaSelfcheckResponse(**result_dict)
        log_event("pyaterochka_selfcheck.done", status=result.status)
        return result
    except ToolError:
        raise
    except Exception as exc:
        log_event("pyaterochka_selfcheck.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"pyaterochka_selfcheck failed: {exc}"))


# END_BLOCK_SELFCHECK

apply_compact_output_schemas(mcp)
register_reference_resources(mcp)
