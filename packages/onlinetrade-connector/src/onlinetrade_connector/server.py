"""OnlineTrade.ru MCP connector.

OnlineTrade sits behind ServicePipe's JavaScript challenge loader and
``/xpvnsulc/`` image-rotation check: anonymous HTTPS requests to ``/`` and
``/sitesearch.html`` receive a ~1.7 KB ServicePipe spinner shell instead of
catalog HTML. Every read here runs in the operator's own Chrome over CDP,
parses the rendered DOM with shared helpers (``mcp_core.dom.JS_HELPERS``), and
raises ``ChallengeRequiredError`` whenever ServicePipe asks for human action.

Verified live 2026-12-04 on the owner's machine:
  * anonymous HTTP ``/`` and ``/sitesearch.html`` -> HTTP 200 ~1.7 KB
    ServicePipe JS shell (``servicepipe.tech/loaders/...`` + ``#id_spinner``);
    ``robots.txt`` lists ``Disallow: /xpvnsulc/``.
  * ``/sitesearch.html?query=...`` decodes query text in ``windows-1251``
    (cp1251).
  * ``/catalogue/p-<id>.html`` redirects cleanly to the canonical product card.

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC.
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose read-only OnlineTrade.ru product search, cards and CLI-only tri-state selfcheck over CDP.
# SCOPE: Paced CDP browser rendering, validated TTL cache admission, ServicePipe wall detection and FastMCP wiring.
# DEPENDS: FastMCP; mcp_core CDP/cache/errors/kit/logging/output_schema/pacing/redact/resilience/resources; extract; models_output; settings; shape_reference.
# LINKS: M-ONLINETRADE; M-KIT; M-DOM; M-COMPARE; M-MARKETPLACE; R-ONLINETRADE-CONNECTOR; R-NO-FABRICATION; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; R-NAV-HOSTS.invariant.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _polite_wait: Enforce this connector's live pacing floor via mcp_core.kit.polite_wait.
# _extract_product_id: Validate bare numeric SKU codes or host-checked onlinetrade.ru URLs.
# _search_item_from_tile: Map one extracted tile onto OnlinetradeSearchItemOut.
# _is_servicepipe_wall: Detect positive ServicePipe /xpvnsulc/ or JS-loader wall evidence.
# _reject_servicepipe_wall: Invalidate cached walls and raise ChallengeRequiredError.
# _cdp_render: Delegate paced browser navigation and JS extraction to mcp_core.kit.render_json.
# onlinetrade_search: Render search results, distinguish empty search from drift, cache only healthy payloads.
# onlinetrade_card: Validate SKU/URL, render canonical /catalogue/p-<id>.html card, cache only healthy cards.
# onlinetrade_selfcheck: Uncached tri-state CLI canary gated on shape reference and readable prices; not an MCP tool.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import datetime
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
from mcp_core.kit import polite_wait, render_json
from mcp_core.logging import log_event
from mcp_core.output_schema import apply_compact_output_schemas
from mcp_core.pacing import Pacer
from mcp_core.redact import redact_error_text as _redact
from mcp_core.resources import register_reference_resources
from mcp_core.transport.chrome_cdp import NavBlocked
from pydantic import Field

from onlinetrade_connector import extract
from onlinetrade_connector.models_output import (
    MetaOut,
    OnlinetradeCardResponse,
    OnlinetradeSearchItemOut,
    OnlinetradeSearchResponse,
    OnlinetradeSelfcheckResponse,
)
from onlinetrade_connector.settings import get_settings
from onlinetrade_connector.shape_reference import SEARCH_REQUIRED_KEYS, SEARCH_SHAPE_REFERENCE

# START_BLOCK_RUNTIME_STATE
_settings = get_settings()

SERVER_VERSION = "2.12.0"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

ALLOWED_HOSTS = extract.ALLOWED_HOSTS
SITE_BASE = extract.SITE_BASE
SEARCH_URL = extract.SEARCH_URL
HOME_URL = extract.HOME_URL

MAX_BODY_BYTES = _settings.max_body_bytes
_min_gap = _settings.min_gap

_SEARCH_EXTRACT_JS = extract.SEARCH_EXTRACT_JS
_CARD_EXTRACT_JS = extract.CARD_EXTRACT_JS
_SELFCHECK_QUERY = "Intel Core i5"

mcp = FastMCP(
    name="onlinetrade-connector",
    version=SERVER_VERSION,
    instructions=(
        "OnlineTrade.ru electronics and household catalog: search and product cards. "
        "Every read runs in the operator's own Chrome over CDP — ServicePipe blocks "
        "anonymous HTTP access. Start with onlinetrade_search; onlinetrade_card takes "
        "a numeric product code (Код товара) or an onlinetrade.ru product URL. "
        "Every tool's full field list and error codes are MCP resources "
        "(`guide://<source>/<tool>`); all error codes together are `marketplace://errors`."
    ),
)

_cache: TTLCache = TTLCache(ttl_s=_settings.cache_ttl, max_entries=128)
_pacer = Pacer(_min_gap)
_cdp_lock = asyncio.Lock()
# END_BLOCK_RUNTIME_STATE


# START_BLOCK_TRANSPORT_AND_GUARDS
async def _polite_wait() -> None:
    """Space OnlineTrade navigations out via ``_min_gap`` (kept as a module seam)."""
    await polite_wait(_pacer, _min_gap)


def _extract_product_id(raw: str) -> str | None:
    """Validate a bare numeric SKU code or host-checked onlinetrade.ru product URL."""
    return extract.extract_product_id(raw)


def _search_item_from_tile(tile: dict[str, Any]) -> OnlinetradeSearchItemOut:
    """Map one extracted search tile onto the public wire shape."""
    return extract.search_item_from_tile(tile)


def _is_servicepipe_wall(data: dict[str, Any]) -> bool:
    """Detect positive ServicePipe challenge or /xpvnsulc/ wall markers."""
    return extract.is_servicepipe_wall(data)


def _reject_servicepipe_wall(payload: dict[str, Any], url: str) -> None:
    """Guard fresh and cached payloads before any catalog mapping."""
    if _is_servicepipe_wall(payload):
        _cache.invalidate(url)
        _pacer.record_refusal()
        raise_tool_error(
            ChallengeRequiredError(
                "OnlineTrade requires user action: open www.onlinetrade.ru in the scraping-profile "
                "Chrome, pass the ServicePipe check, then retry.",
                provider="onlinetrade",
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
        raise_tool_error(NotFoundError("OnlineTrade product card not found (HTTP 404)."))
    if exc.status == 429:
        _pacer.record_refusal()
        raise_tool_error(RateLimitedError("onlinetrade", retry_after_s=60.0))
    _pacer.record_refusal()
    raise_tool_error(
        TransportDownError(
            f"OnlineTrade navigation blocked (HTTP {exc.status}). Open www.onlinetrade.ru in the "
            "scraping-profile Chrome, pass any ServicePipe check, then retry."
        )
    )


# END_BLOCK_TRANSPORT_AND_GUARDS


# START_BLOCK_MCP_TOOLS
@mcp.tool(
    name="onlinetrade_search",
    annotations=ToolAnnotations(
        title="OnlineTrade Search",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def onlinetrade_search(
    query: Annotated[
        str,
        Field(min_length=1, max_length=200, description="Search text, e.g. 'Intel Core i5-14600K' or 'ноутбук'"),
    ],
    ctx: Context | None = None,
) -> OnlinetradeSearchResponse:
    """Search OnlineTrade.ru, rendered in the operator's Chrome over CDP.

    price_rub is the regular everyday price and is None when absent or when only
    a conditional club price is displayed — never 0. Separate ON-club prices
    appear in club_price_rub; ON-bonus cashback amounts are never prices.
    An explicit zero-match page returns count=0 with an info:no_results note
    rather than an error.

    Full field list and error codes: `guide://onlinetrade/onlinetrade_search`.
    """
    log_event("onlinetrade_search.start", query=query[:60])
    try:
        cleaned = query.strip()
        if not cleaned:
            raise_tool_error(BadRequestError("query must contain non-whitespace characters"))
        url = extract.build_search_url(cleaned)
        cached = _cache.get(url)
        if cached is not None:
            payload, tier = cached, "cache"
        else:
            try:
                payload = await _cdp_render(url, _SEARCH_EXTRACT_JS, wait_ms=8000, ctx=ctx)
            except NavBlocked as exc:
                _raise_nav_blocked(exc)
            tier = "cdp"

        _reject_servicepipe_wall(payload, url)
        items_raw = payload.get("items") if isinstance(payload.get("items"), list) else []

        if not items_raw and payload.get("empty_notice") is True:
            result = OnlinetradeSearchResponse(query=cleaned, tier_used=tier, count=0, items=[])
            attached = R.attach_meta(
                result.model_dump(by_alias=True, exclude={"meta"}),
                ["info:no_results: OnlineTrade reported zero matches for this query"],
                source="onlinetrade_search",
            )
            result.meta = MetaOut(**attached["_meta"])
            if tier == "cdp" and result.meta.healthy:
                _cache.set(url, payload)
            return result

        if not items_raw:
            raise_tool_error(
                ParserDriftError(
                    "rendered OnlineTrade search page yielded zero product tiles without an empty-search notice — "
                    "the DOM shape may have moved; verify manually"
                )
            )

        items = [_search_item_from_tile(it) for it in items_raw if isinstance(it, dict)]
        warnings: list[str] = R.validate_items(
            [it.model_dump() for it in items],
            require_title=True,
            absent_price="no_prices_on_page",
        )
        drift = R.shape_drift_warning(payload, ((key,) for key in SEARCH_REQUIRED_KEYS), source="onlinetrade_search")
        if drift:
            warnings.append(drift)

        result = OnlinetradeSearchResponse(query=cleaned, tier_used=tier, count=len(items), items=items)
        attached = R.attach_meta(
            result.model_dump(by_alias=True, exclude={"meta"}),
            warnings,
            source="onlinetrade_search",
        )
        result.meta = MetaOut(**attached["_meta"])
        # R-CACHE-VALIDATED: cache only validated healthy payloads so degraded reads recover immediately.
        if tier == "cdp" and result.meta.healthy:
            _cache.set(url, payload)
        return result
    except ToolError:
        raise
    except Exception as exc:
        log_event("onlinetrade_search.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"onlinetrade_search failed: {exc}"))


@mcp.tool(
    name="onlinetrade_card",
    annotations=ToolAnnotations(
        title="OnlineTrade Product Card",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def onlinetrade_card(
    product_id_or_url: Annotated[
        str,
        Field(
            min_length=1,
            max_length=400,
            description=(
                "OnlineTrade numeric product code (Код товара, e.g. '3954067') or full onlinetrade.ru "
                "product URL ending in -<digits>.html"
            ),
        ),
    ],
    ctx: Context | None = None,
) -> OnlinetradeCardResponse:
    """Fetch one OnlineTrade.ru product card in the operator's Chrome over CDP.

    price_rub is the regular everyday price and is None when absent or club-only
    — never 0. old_price_rub is the displayed strikethrough price; club_price_rub
    holds any separately shown ON-club member price.

    Full field list and error codes: `guide://onlinetrade/onlinetrade_card`.
    """
    log_event("onlinetrade_card.start", input=product_id_or_url[:80])
    try:
        product_id = _extract_product_id(product_id_or_url)
        if product_id is None:
            raise_tool_error(
                BadRequestError(
                    f"could not extract an OnlineTrade product code from {product_id_or_url!r}; "
                    "pass a numeric Код товара (4..12 digits, e.g. '3954067') or an onlinetrade.ru "
                    "/catalogue/...-<digits>.html URL"
                )
            )
        # Rebuild strictly from SITE_BASE + validated digits so caller input never steers Chrome.
        url = extract.build_card_url(product_id)
        cached = _cache.get(url)
        if cached is not None:
            payload, tier = cached, "cache"
        else:
            try:
                payload = await _cdp_render(url, _CARD_EXTRACT_JS, wait_ms=8000, ctx=ctx)
            except NavBlocked as exc:
                _raise_nav_blocked(exc, allow_not_found=True)
            tier = "cdp"

        _reject_servicepipe_wall(payload, url)
        if extract.is_card_not_found(payload):
            _cache.invalidate(url)
            raise_tool_error(NotFoundError(f"OnlineTrade product {product_id} was not found."))

        result, card_warnings = extract.card_from_payload(payload, requested_id=product_id, fallback_url=url, tier=tier)
        if result.title is None and result.price_rub is None and result.club_price_rub is None:
            raise_tool_error(
                ParserDriftError(
                    "rendered OnlineTrade card has neither title nor price — the card shape moved; verify manually"
                )
            )

        card_dict = result.model_dump(by_alias=True, exclude={"meta"})
        attached = R.attach_meta(
            card_dict,
            [*R.validate_offer(card_dict), *card_warnings],
            source="onlinetrade_card",
        )
        result.meta = MetaOut(**attached["_meta"])
        # R-CACHE-VALIDATED: admit only healthy cards; out-of-stock cards without price stay healthy and cacheable.
        if tier == "cdp" and result.meta.healthy:
            _cache.set(url, payload)
        return result
    except ToolError:
        raise
    except Exception as exc:
        log_event("onlinetrade_card.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"onlinetrade_card failed: {exc}"))


# END_BLOCK_MCP_TOOLS


# START_BLOCK_SELFCHECK
# CLI-only drift canary: ``marketplace-mcp doctor`` imports and calls
# onlinetrade_selfcheck() directly. Deliberately NOT registered as an MCP tool.
async def onlinetrade_selfcheck(ctx: Context | None = None) -> OnlinetradeSelfcheckResponse:
    """Structural drift canary for OnlineTrade.ru (tri-state, uncached).

    Renders one live search page in the operator's Chrome, checks positive
    ServicePipe walls as ``inconclusive`` (``blocked``), verifies required
    extractor keys against ``SEARCH_SHAPE_REFERENCE``, and gates health on
    readable everyday prices through ``_search_item_from_tile``
    (``R-SELFCHECK-GATES-PRICE``).
    """
    log_event("onlinetrade_selfcheck.start")
    try:
        result = await _onlinetrade_selfcheck_impl(ctx)
        log_event("onlinetrade_selfcheck.done", status=result.status)
        return result
    except ToolError:
        raise
    except Exception as exc:
        log_event("onlinetrade_selfcheck.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"onlinetrade_selfcheck failed: {exc}"))


async def _onlinetrade_selfcheck_impl(ctx: Context | None) -> OnlinetradeSelfcheckResponse:
    checks: dict[str, dict[str, Any]] = {}
    baseline = "cdp-search-shape-v1"
    url = extract.build_search_url(_SELFCHECK_QUERY)
    try:
        async with asyncio.timeout(90):
            payload = await _cdp_render(url, _SEARCH_EXTRACT_JS, wait_ms=8000, ctx=ctx)
    except TimeoutError:
        checks["search"] = R.selfcheck_entry(
            "inconclusive", baseline=baseline, reason="timeout", notes=["render exceeded 90s"]
        )
    except NavBlocked as exc:
        if exc.status == 429:
            nav_reason = "rate_limited"
        elif exc.status in (401, 403, 407, 503):
            nav_reason = "blocked"
        elif exc.status == 404:
            nav_reason = "baseline_gone"
        else:
            nav_reason = "transport_down"
        checks["search"] = R.selfcheck_entry(
            "inconclusive",
            baseline=baseline,
            reason=nav_reason,
            notes=[f"HTTP {exc.status} navigating search baseline"],
        )
    except Exception as exc:
        checks["search"] = R.selfcheck_error_entry(exc, baseline=baseline)
    else:
        items_raw = payload.get("items") if isinstance(payload.get("items"), list) else []
        if _is_servicepipe_wall(payload):
            checks["search"] = R.selfcheck_entry(
                "inconclusive",
                baseline=baseline,
                reason="blocked",
                notes=["ServicePipe challenge or /xpvnsulc/ check in rendered page"],
            )
        elif items_raw:
            live_signature = R.shape_signature(payload)
            drift = R.diff_keys(SEARCH_SHAPE_REFERENCE, live_signature)
            missing_required = [
                key for key in SEARCH_REQUIRED_KEYS if not any(entry.startswith(f"{key}:") for entry in live_signature)
            ]
            if missing_required:
                checks["search"] = R.selfcheck_entry(
                    "drift",
                    baseline=baseline,
                    reason="shape_drift",
                    notes=[
                        f"{len(items_raw)} tiles extracted",
                        f"required paths missing: {', '.join(missing_required)}",
                    ],
                    shape_missing=drift["missing"],
                    shape_added=drift["added"],
                )
            else:
                items = [_search_item_from_tile(it) for it in items_raw if isinstance(it, dict)]
                priced = [it for it in items if it.price_rub is not None]
                if reason := R.price_gate(len(items), len(priced)):
                    checks["search"] = R.selfcheck_entry(
                        "drift",
                        baseline=baseline,
                        reason=reason,
                        priced=0,
                        notes=["no tile carries a regular price the search tool can read"],
                    )
                else:
                    item_warnings = R.validate_items(
                        [it.model_dump() for it in items],
                        require_title=True,
                        absent_price="no_prices_on_page",
                    )
                    blocking = [w for w in item_warnings if not w.startswith("info:")]
                    if blocking:
                        checks["search"] = R.selfcheck_entry(
                            "drift",
                            baseline=baseline,
                            reason="parse_smoke_failed",
                            priced=len(priced),
                            notes=blocking[:4],
                        )
                    else:
                        notes = [f"{len(items_raw)} tiles extracted", "shape matches the captured reference"]
                        if drift["added"]:
                            notes.append(f"{len(drift['added'])} new paths vs baseline (informational)")
                        checks["search"] = R.selfcheck_entry(
                            "healthy",
                            baseline=baseline,
                            notes=notes,
                            shape_added=drift["added"],
                            priced=len(priced),
                        )
        elif payload.get("empty_notice") is True:
            checks["search"] = R.selfcheck_entry(
                "inconclusive",
                baseline=baseline,
                reason="baseline_gone",
                notes=[f"canary query {_SELFCHECK_QUERY!r} returned explicit empty-search notice"],
            )
        else:
            checks["search"] = R.selfcheck_entry(
                "drift", baseline=baseline, reason="parse_smoke_failed", notes=["zero tiles"]
            )

    result_dict = R.selfcheck_result(
        "onlinetrade",
        checks,
        required=("search",),
        server_version=SERVER_VERSION,
        server_started_at=SERVER_STARTED_AT,
        process_id=None,
    )
    return OnlinetradeSelfcheckResponse(**result_dict)


# END_BLOCK_SELFCHECK

apply_compact_output_schemas(mcp)
register_reference_resources(mcp)
