"""Lenta (lenta.com) MCP connector.

Lenta gates all anonymous HTTP endpoints (``lenta.com``, ``api.lenta.com``,
``lenta.com/api-gateway/...``) behind Qrator JavaScript proof-of-work (HTTP 401
with ``/__qrator/qauth.js``). Inside the operator's Chrome over CDP (Tier 2 —
zero login required, zero CAPTCHA), Qrator clears automatically within ~4s and
initializes anonymous guest session cookies (``Utk_DvcGuid``,
``Utk_SessionToken``, ``App_Cache_CitySlug``), enabling clean same-origin JSON
API reads:
  - ``POST /api-gateway/v1/catalog/items`` — genuine text search (separate from
    ``/catalog/items/recommendations``, so nonsense queries return 0 items).
  - ``GET /api-gateway/v1/catalog/items/{id}`` — full product card with
    attributes, nutrition, regular vs Карта №1 prices, and weighted unit rates.

Grocery data-truth invariants (verified live 2026-12-04):
  - ``price_rub`` is ALWAYS the regular everyday single-unit/quantum price
    WITHOUT Карта №1 (``priceRegular`` when ``isLoyaltyCardPrice=true``).
  - Conditional «Карта №1» loyalty-card prices stay strictly in
    ``card_price_rub``; multi-unit bulk tiers stay in ``wholesale_price_rub``.
  - Out-of-stock, blocked-for-sale (``isBlockedForSale=true``), zero, or
    missing prices are ``None`` — never ``0``.
  - Weighted produce exposes explicit ``unit`` (selling quantum, e.g.
    ``"0.7 кг"``), ``weight_g``, ``unit_price_rub`` (regular per 1 kg), and
    ``card_unit_price_rub`` (Карта №1 per 1 kg).
  - Embedded buyer reviews never emit reviewer PII (``R-NO-PERSONAL-DATA``).

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC. Use
``log_event`` (stderr).
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose read-only Lenta grocery search, product cards, and CLI selfcheck over Chrome CDP in-page JSON API.
# SCOPE: Paced CDP open_page + streaming capped in-page fetch, strict host/ID checks, loyalty/weight truth, validated caching.
# DEPENDS: FastMCP; mcp_core grocery_location/CDP/cache/errors/kit/logging/output_schema/pacing/redact/resilience/resources; parser; models_output; settings; shape_reference.
# LINKS: M-LENTA; M-LENTA-PARSER; M-CHROME-CDP; M-KIT; R-NO-FABRICATION; R-INPUT-TRUST; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; R-NO-PERSONAL-DATA; R-STDOUT; R-GROCERY-LOCATION.routing; R-GROCERY-LOCATION.privacy.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _polite_wait: Space Lenta CDP operations via mcp_core.kit.polite_wait.
# _cdp_api_call: Open lenta.com root in Chrome CDP, wait passively for guest session cookies, and run capped fetch.
# _classify_response: Map HTTP errors, 404, 429, Qrator challenges, and malformed JSON to typed ToolErrors.
# _fetch_search_json: Fetch and validate catalog/items search JSON with R-CACHE-VALIDATED admission.
# _fetch_card_json: Fetch and validate catalog/items/{id} card JSON with R-CACHE-VALIDATED admission.
# lenta_search: Expose a validated observed city or unknown, never an implicit header default.
# lenta_card: Fetch one Lenta product card by validated numeric ID or lenta.com URL.
# lenta_selfcheck: CLI-only uncached tri-state drift canary chaining search into card.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import datetime
import json
import os
from contextvars import ContextVar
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
    UpstreamTimeoutError,
    raise_tool_error,
    raise_tool_error_from,
)
from mcp_core.grocery_location import current_location, region_slug
from mcp_core.kit import bounded_attempt, on_bot_check_page, polite_wait
from mcp_core.logging import log_event
from mcp_core.offer_context import LoadReceipt
from mcp_core.output_schema import apply_compact_output_schemas
from mcp_core.pacing import Pacer
from mcp_core.redact import redact_error_text as _redact
from mcp_core.resources import register_reference_resources
from mcp_core.transport.chrome_cdp import NavBlocked, NavigationPolicyError, open_page
from pydantic import Field

from lenta_connector import parser
from lenta_connector.models_output import (
    LentaCardResponse,
    LentaProduct,
    LentaSearchResponse,
    LentaSelfcheckEntry,
    LentaSelfcheckResponse,
    MetaOut,
)
from lenta_connector.settings import get_settings
from lenta_connector.shape_reference import CARD_REQUIRED_KEYS, SEARCH_REQUIRED_KEYS

_settings = get_settings()

SERVER_VERSION = "3.1.2"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

SITE_BASE = parser.SITE_BASE
ALLOWED_HOSTS = parser.ALLOWED_HOSTS
MAX_BODY_BYTES = _settings.max_body_bytes
TIMEOUT = _settings.timeout
_min_gap = _settings.min_gap

mcp = FastMCP(
    name="lenta-connector",
    version=SERVER_VERSION,
    instructions=(
        "Lenta (lenta.com) Russian grocery hypermarket chain: text search and product cards via "
        "in-page api-gateway JSON inside the operator's Chrome over CDP (Qrator blocks plain HTTP; "
        "no login required). Everyday price_rub never mixes conditional 'Карта №1' prices "
        "(card_price_rub) or bulk tiers (wholesale_price_rub). "
        "Every tool's full field list and error codes are MCP resources (`guide://<source>/<tool>`); "
        "all error codes together are `marketplace://errors`."
    ),
)

_pacer = Pacer(_min_gap)
_cdp_lock = asyncio.Lock()
_cache: TTLCache[tuple[dict[str, Any], str]] = TTLCache(ttl_s=_settings.cache_ttl, max_entries=128)
_BYPASS_CACHE: ContextVar[bool] = ContextVar("_lenta_bypass_cache", default=False)


# START_BLOCK_CDP_TRANSPORT

# Transport only: wait passively for Lenta's anonymous guest session cookies
# (set automatically once Qrator clears), then execute a same-origin streaming
# fetch bounded by ``args.cap`` bytes so an oversized response cannot OOM CDP.
_JS_LENTA_API_CALL = """async (args) => {
    const getCk = (name) => {
        const m = document.cookie.match(new RegExp('(?:^|; )' + name + '=([^;]*)'));
        return m ? decodeURIComponent(m[1]) : '';
    };
    const deadline = Date.now() + (args.cookieWaitMs || 6000);
    while (Date.now() < deadline) {
        const ready = document.readyState !== 'loading';
        const hasSession = !!(getCk('Utk_SessionToken') && getCk('Utk_DvcGuid'));
        const hasCity = !!(getCk('App_Cache_City') && getCk('App_Cache_CitySlug'));
        const bodyLen = (document.body && document.body.innerText || '').length;
        if (ready && hasSession && hasCity && bodyLen > 200) break;
        await new Promise((r) => setTimeout(r, 250));
    }
    const devId = getCk('Utk_DvcGuid');
    const sess = getCk('Utk_SessionToken');
    const userSess = getCk('UserSessionId');
    const domain = getCk('App_Cache_CitySlug');
    if (!devId || !sess) {
        return JSON.stringify({
            status: 401,
            text: document.documentElement ? document.documentElement.outerHTML.slice(0, 1024) : '',
            region: domain,
            noSession: true,
        });
    }
    const headers = {
        'accept': 'application/json',
        'content-type': 'application/json',
        'app-version': '0.0.2',
        'client': 'angular_web_0.0.2',
        'deviceid': devId,
        'sessiontoken': sess,
        'x-delivery-mode': args.deliveryMode || 'pickup',
        'x-device-id': devId,
        'x-device-os': 'Web',
        'x-device-web-platform': 'desktop_web',
        'x-domain': domain || 'moscow',
        'x-platform': 'omniweb',
        'x-query-host': 'lenta.com',
        'x-retail-brand': 'lo',
    };
    if (userSess) headers['x-user-session-id'] = userSess;
    const opts = { method: args.method || 'GET', headers, credentials: 'include' };
    if (args.body !== null && args.body !== undefined) {
        opts.body = JSON.stringify(args.body);
    }
    const res = await fetch(args.url, opts);
    if (!res.body || !res.body.getReader) {
        const txt = await res.text();
        if (txt.length > args.cap) return JSON.stringify({status: 0, text: 'BODY_CAP_EXCEEDED', region: domain});
        return JSON.stringify({status: res.status, text: txt, region: domain});
    }
    const reader = res.body.getReader();
    let total = 0;
    const chunks = [];
    while (true) {
        const {done, value} = await reader.read();
        if (done) break;
        total += value.length;
        if (total > args.cap) {
            try { await reader.cancel(); } catch (_) {}
            return JSON.stringify({status: 0, text: 'BODY_CAP_EXCEEDED', region: domain});
        }
        chunks.push(value);
    }
    const buf = new Uint8Array(total);
    let off = 0;
    for (const c of chunks) { buf.set(c, off); off += c.length; }
    return JSON.stringify({status: res.status, text: new TextDecoder().decode(buf), region: domain});
}"""


async def _polite_wait() -> None:
    """Space Lenta CDP navigations via ``_min_gap`` (kept as a module seam)."""
    await polite_wait(_pacer, _min_gap)


async def _cdp_api_call(
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
) -> tuple[int, str, str]:
    """Open ``lenta.com`` in Chrome CDP and run one capped same-origin api-gateway request."""
    await _polite_wait()
    url = f"{SITE_BASE}{path}"

    async def _attempt() -> tuple[int, str, str]:
        async with (
            _cdp_lock,
            open_page(
                f"{SITE_BASE}/",
                wait_ms=3000,
                wait_for_dom_parsed=True,
                allowed_hosts=ALLOWED_HOSTS,
            ) as page,
        ):
            if on_bot_check_page(page.url):
                return 401, "__qrator/qauth.js", ""
            raw = await page.evaluate(
                _JS_LENTA_API_CALL,
                {
                    "url": url,
                    "method": method,
                    "body": body,
                    "cap": MAX_BODY_BYTES,
                    "cookieWaitMs": int(_settings.qrator_wait_s * 1000),
                    "deliveryMode": _settings.delivery_mode,
                },
            )
        parsed = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(parsed, dict):
            return 0, "", ""
        return int(parsed.get("status") or 0), str(parsed.get("text") or ""), str(parsed.get("region") or "")

    try:
        status, text, region = await bounded_attempt(_attempt(), timeout_s=max(1.0, float(TIMEOUT)))
    except TimeoutError as exc:
        raise_tool_error(UpstreamTimeoutError(f"lenta CDP timeout after {TIMEOUT}s", provider="lenta"))
        raise AssertionError("unreachable") from exc  # pragma: no cover
    except NavBlocked as exc:
        _pacer.record_refusal()
        if exc.status == 429:
            raise_tool_error(RateLimitedError("lenta"))
        raise_tool_error(
            ChallengeRequiredError(
                f"lenta navigation blocked by anti-bot check (HTTP {exc.status or 'unknown'})",
                provider="lenta",
                challenge_type="qrator",
            )
        )
        raise AssertionError("unreachable") from exc  # pragma: no cover
    except NavigationPolicyError as exc:
        raise_tool_error(TransportDownError(_redact(str(exc)), provider="lenta"))
        raise AssertionError("unreachable") from exc  # pragma: no cover
    except ToolError:
        raise
    except Exception as exc:
        raise_tool_error(TransportDownError(f"lenta CDP error: {_redact(str(exc))}", provider="lenta"))
        raise AssertionError("unreachable") from exc  # pragma: no cover

    if status == 200 and text.lstrip().startswith("{"):
        _pacer.record_success()
    return status, text, region


def _classify_response(status: int, text: str, label: str) -> dict[str, Any]:
    """Map Lenta HTTP/CDP statuses and challenge pages to parsed JSON or typed ToolErrors."""
    if text == "BODY_CAP_EXCEEDED":
        raise_tool_error(
            TransportDownError(f"{label}: response body exceeded {MAX_BODY_BYTES} bytes", provider="lenta")
        )
    if status == 429:
        _pacer.record_refusal()
        raise_tool_error(RateLimitedError("lenta"))
    if status == 404:
        raise_tool_error(NotFoundError(f"{label}: item not found at this Lenta store", provider="lenta"))
    if status == 401 or parser.looks_like_challenge(text):
        _pacer.record_refusal()
        raise_tool_error(
            ChallengeRequiredError(
                f"{label}: Qrator check or guest session did not clear in Chrome (HTTP {status})",
                provider="lenta",
                challenge_type="qrator",
            )
        )
    if status >= 500:
        raise_tool_error(TransportDownError(f"{label}: upstream HTTP {status}", provider="lenta", status_code=status))
    if status != 200:
        raise_tool_error(TransportDownError(f"{label}: unexpected HTTP {status}", provider="lenta", status_code=status))
    if not text.strip():
        raise_tool_error(TransportDownError(f"{label}: empty response body", provider="lenta"))
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise_tool_error(ParserDriftError(f"{label}: response is not valid JSON ({exc.msg})", provider="lenta"))
    if not isinstance(data, dict):
        raise_tool_error(ParserDriftError(f"{label}: expected JSON object at top level", provider="lenta"))
    return data


# END_BLOCK_CDP_TRANSPORT
# START_BLOCK_VALIDATION_AND_CACHE


def _effective_validation_row(row: dict[str, Any]) -> dict[str, Any]:
    """Project card_price_rub for structural checks when everyday price_rub is absent without mutating public fields."""
    effective = row.get("price_rub") if row.get("price_rub") is not None else row.get("card_price_rub")
    return {
        "title": row.get("title"),
        "price_rub": effective,
        "in_stock": row.get("in_stock"),
        "rating": row.get("rating"),
        "rating_count": row.get("rating_count"),
    }


def _validate_search_rows(rows: list[dict[str, Any]]) -> list[str]:
    """Validate Lenta search rows; OOS/blocked and card-only rows must not false-alarm no_prices_on_page."""
    if not rows:
        return []
    projected = [_effective_validation_row(row) for row in rows]
    warnings = R.validate_items(projected, require_title=True, absent_price=None)
    in_stock_rows = [row for row in projected if row.get("in_stock") is not False]
    if in_stock_rows:
        existing_codes = {w.split(":")[0] for w in warnings}
        for w in R.validate_items(in_stock_rows, require_title=False, absent_price="no_prices_on_page"):
            if w.split(":")[0] not in existing_codes:
                warnings.append(w)
        blocked_cnt = sum(1 for row in rows if row.get("in_stock") is False)
        if blocked_cnt:
            warnings.append(
                f"info:unavailable_items: {blocked_cnt}/{len(rows)} items are out of stock or blocked for sale (prices=None)"
            )
    else:
        warnings.append(
            f"info:all_out_of_stock: all {len(rows)} returned items are out of stock or blocked for sale (prices=None)"
        )
    loyalty_only = sum(1 for row in rows if row.get("price_rub") is None and row.get("card_price_rub") is not None)
    if loyalty_only:
        warnings.append(
            f"info:loyalty_card_prices: {loyalty_only}/{len(rows)} items quote only a conditional "
            "'Карта №1' price (price_rub=None; see card_price_rub)"
        )
    return warnings


def _cacheable_search(entry: tuple[dict[str, Any], str]) -> bool:
    """R-CACHE-VALIDATED: admit only structurally valid, healthy search payloads."""
    data, _region = entry
    try:
        if any(key not in data for key in SEARCH_REQUIRED_KEYS):
            return False
        parsed = parser.parse_search(data)
        rows = parsed["items"]
        if not rows:
            return parsed["total"] == 0
        warnings = _validate_search_rows(rows)
        return not R.health_warnings(warnings)
    except Exception:
        return False


def _cacheable_card(entry: tuple[dict[str, Any], str], *, product_id: str) -> bool:
    """R-CACHE-VALIDATED: admit only structurally valid, healthy product cards."""
    data, _region = entry
    try:
        if any(key not in data for key in CARD_REQUIRED_KEYS):
            return False
        card, warnings = parser.parse_card(data, product_id=product_id)
        if not card.get("title"):
            return False
        if card.get("in_stock") is not False and card.get("price_rub") is None and card.get("card_price_rub") is None:
            return False
        val_warnings = R.validate_offer(_effective_validation_row(card), require_title=True)
        return not R.health_warnings(warnings + val_warnings)
    except Exception:
        return False


async def _fetch_search_json(query: str, *, offset: int, limit: int) -> tuple[dict[str, Any], str]:
    body = {
        "query": query,
        "filters": {"checkbox": [], "multicheckbox": [], "range": []},
        "sort": {"type": "popular", "order": "desc"},
        "limit": limit,
        "offset": offset,
    }
    cache_key = f"search:{query.lower()}:o{offset}:l{limit}"

    async def fetch() -> tuple[dict[str, Any], str]:
        status, text, region = await _cdp_api_call("POST", "/api-gateway/v1/catalog/items", body=body)
        return _classify_response(status, text, "lenta_search"), region

    # The browser can change regions independently of this process. A target requires fresh evidence.
    if _BYPASS_CACHE.get() or current_location().origin != "connector":
        value = await fetch()
        LoadReceipt().report(0)  # A real load, without a reusable TTL or a shop-reported observation time.
        return value
    return await _cache.get_or_fetch(cache_key, fetch, cache_if=_cacheable_search)


async def _fetch_card_json(product_id: str) -> tuple[dict[str, Any], str]:
    cache_key = f"card:{product_id}"

    async def fetch() -> tuple[dict[str, Any], str]:
        status, text, region = await _cdp_api_call("GET", f"/api-gateway/v1/catalog/items/{product_id}")
        return _classify_response(status, text, "lenta_card"), region

    if _BYPASS_CACHE.get() or current_location().origin != "connector":
        value = await fetch()
        LoadReceipt().report(0)  # A real load, without a reusable TTL or a shop-reported observation time.
        return value
    return await _cache.get_or_fetch(
        cache_key,
        fetch,
        cache_if=lambda entry: _cacheable_card(entry, product_id=product_id),
    )


# END_BLOCK_VALIDATION_AND_CACHE
# START_BLOCK_TOOLS


@mcp.tool(
    name="lenta_search",
    annotations=ToolAnnotations(
        title="Lenta Grocery Search",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def lenta_search(
    query: Annotated[
        str,
        Field(
            min_length=2,
            max_length=200,
            description="Grocery search query in Russian or Latin (e.g. 'молоко 3.2%', 'кофе молотый', 'яблоки').",
        ),
    ],
    offset: Annotated[int, Field(default=0, ge=0, le=1000, description="0-based item offset for pagination.")] = 0,
    limit: Annotated[int, Field(default=20, ge=1, le=40, description="Maximum items to return (1..40).")] = 20,
    ctx: Context | None = None,
) -> LentaSearchResponse:
    """Search Lenta (lenta.com) grocery catalog through the operator's Chrome over CDP.

    Qrator blocks anonymous HTTP; Chrome clears Qrator automatically without
    login and reads Lenta's public `api-gateway/v1/catalog/items` endpoint.
    Regular everyday `price_rub` (without Карта №1) stays strictly separate
    from conditional `card_price_rub` («Карта №1») and bulk-tier
    `wholesale_price_rub`. Weighted items expose selling quantum in
    `unit`/`weight_g` and per-kg rates in `unit_price_rub`/`card_unit_price_rub`.

    Missing, zero, out-of-stock, or blocked-for-sale prices are None — never 0.
    Zero matches return an empty healthy list with `info:no_results`.

    Full field list and error codes: `guide://lenta/lenta_search`.
    """
    text = (query or "").strip()
    if len(text) < 2:
        raise_tool_error(BadRequestError("query must be at least 2 characters"))

    log_event("lenta_search.start", query=text, offset=offset, limit=limit)
    try:
        data, region = await _fetch_search_json(text, offset=offset, limit=limit)
        region = region_slug(region)
        if any(key not in data for key in SEARCH_REQUIRED_KEYS):
            raise_tool_error(
                ParserDriftError(
                    "lenta_search: api-gateway payload missing required keys (items/total)", provider="lenta"
                )
            )
        try:
            parsed = parser.parse_search(data)
        except ValueError as exc:
            raise_tool_error(ParserDriftError(f"lenta_search: {exc}", provider="lenta"))

        raw_rows: list[dict[str, Any]] = list(parsed["items"])[:limit]
        warnings: list[str] = []
        if not raw_rows:
            warnings.append(f"info:no_results: Lenta found no products for {text!r}")
        else:
            if all(not (row.get("title") or row.get("price_rub") or row.get("card_price_rub")) for row in raw_rows):
                raise_tool_error(
                    ParserDriftError(
                        f"lenta_search: {len(raw_rows)} items arrived without titles or prices — API shape drifted",
                        provider="lenta",
                    )
                )
            warnings.extend(_validate_search_rows(raw_rows))

        items = [LentaProduct.model_validate(row) for row in raw_rows]
        healthy = not R.health_warnings(warnings)
        total = parsed["total"]
        has_more = bool(total is not None and (offset + len(items)) < total)
        log_event("lenta_search.done", query=text, returned=len(items), total=total, region=region)
        return LentaSearchResponse(
            query=text,
            region=region,
            offset=offset,
            limit=limit,
            total_available=total,
            has_more=has_more,
            returned=len(items),
            items=items,
            meta=MetaOut(
                source="lenta_search",
                healthy=healthy,
                warnings=R.bound_warnings(warnings),
                extraction="cdp_api_search",
            ),
        )
    except ToolError:
        raise
    except Exception as exc:
        log_event("lenta_search.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"lenta_search failed: {exc}"), provider="lenta")


@mcp.tool(
    name="lenta_card",
    annotations=ToolAnnotations(
        title="Lenta Product Card",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def lenta_card(
    product_id_or_url: Annotated[
        str,
        Field(
            min_length=1,
            max_length=300,
            description=(
                "Numeric Lenta catalog item ID (e.g. '359472') or full product URL on "
                "https://lenta.com/product/<slug>-<id>/ — take it from lenta_search."
            ),
        ),
    ],
    ctx: Context | None = None,
) -> LentaCardResponse:
    """Fetch full detail for one Lenta product via Chrome CDP: prices, nutrition, ingredients, stock.

    Input is strictly host- and shape-validated before any browser call.
    Regular everyday `price_rub` (without Карта №1) stays separate from
    `card_price_rub` («Карта №1») and `wholesale_price_rub`. Missing, zero, or
    blocked/OOS prices are None — never 0. Embedded reviewer names are stripped.

    Full field list and error codes: `guide://lenta/lenta_card`.
    """
    pid = parser.extract_product_id(product_id_or_url)
    if not pid:
        raise_tool_error(
            BadRequestError(
                f"invalid product_id_or_url {product_id_or_url!r}: expected numeric Lenta item ID or https://lenta.com/product/<slug>-<id>/ URL"
            )
        )

    log_event("lenta_card.start", product_id=pid)
    try:
        data, region = await _fetch_card_json(pid)
        if any(key not in data for key in CARD_REQUIRED_KEYS):
            raise_tool_error(
                ParserDriftError(
                    f"lenta_card: api-gateway card payload missing required keys for id={pid}", provider="lenta"
                )
            )
        try:
            card, warnings = parser.parse_card(data, product_id=pid)
        except ValueError as exc:
            raise_tool_error(ParserDriftError(f"lenta_card: {exc}", provider="lenta"))

        warnings.extend(R.validate_offer(_effective_validation_row(card), require_title=True))
        healthy = not R.health_warnings(warnings)
        log_event("lenta_card.done", product_id=pid, price=card.get("price_rub"), card_price=card.get("card_price_rub"))
        return LentaCardResponse.model_validate(
            {
                **card,
                "region": region_slug(region),
                "meta": MetaOut(
                    source="lenta_card",
                    healthy=healthy,
                    warnings=R.bound_warnings(warnings),
                    extraction="cdp_api_card",
                ),
            }
        )
    except ToolError:
        raise
    except Exception as exc:
        log_event("lenta_card.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"lenta_card failed: {exc}"), provider="lenta")


# END_BLOCK_TOOLS
# START_BLOCK_SELFCHECK


# CLI-only drift canary: ``marketplace-mcp doctor`` imports and calls lenta_selfcheck()
# directly. Deliberately NOT registered as an MCP tool.
async def lenta_selfcheck(ctx: Context | None = None) -> LentaSelfcheckResponse:
    """Probe Lenta search and card api-gateway JSON uncached via CDP and return a tri-state verdict."""
    log_event("lenta_selfcheck.start")
    checks: dict[str, LentaSelfcheckEntry] = {}
    probe_id: str | None = None

    token = _BYPASS_CACHE.set(True)
    try:
        try:
            search = await lenta_search(query=_settings.selfcheck_query, offset=0, limit=5, ctx=None)
            priced = [item for item in search.items if item.price_rub is not None]
            reason = R.price_gate(len(search.items), len(priced))
            if reason is None and not search.items:
                reason = "empty_search"
            elif reason is None and not search.meta.healthy:
                reason = "unhealthy"
            healthy = bool(search.items) and bool(priced) and search.meta.healthy
            notes = [] if healthy else (list(search.meta.warnings) or ["search parsed but produced no priced items"])
            checks["search"] = LentaSelfcheckEntry.model_validate(
                {
                    "state": "healthy" if healthy else "drift",
                    "detail": (
                        f"extraction={search.meta.extraction} returned={search.returned} "
                        f"total={search.total_available} priced={len(priced)} region={search.region!r}"
                    ),
                    "notes": notes,
                    "reason": reason,
                    "priced": len(priced),
                }
            )
            for item in search.items:
                if item.product_id and item.price_rub is not None and item.in_stock is not False:
                    probe_id = item.product_id
                    break
            if not probe_id:
                for item in search.items:
                    if item.product_id:
                        probe_id = item.product_id
                        break
        except Exception as exc:
            err_entry = R.selfcheck_error_entry(exc, baseline=_settings.selfcheck_query)
            err_entry["detail"] = _redact(str(exc))[:200]
            checks["search"] = LentaSelfcheckEntry.model_validate(err_entry)

        if probe_id:
            try:
                card = await lenta_card(product_id_or_url=probe_id, ctx=None)
                healthy = bool(card.title) and card.price_rub is not None and card.meta.healthy
                notes = [] if healthy else (list(card.meta.warnings) or ["card parsed without title or everyday price"])
                checks["card"] = LentaSelfcheckEntry.model_validate(
                    {
                        "state": "healthy" if healthy else "drift",
                        "detail": (
                            f"title={card.title[:35]!r} price={card.price_rub} "
                            f"card_price={card.card_price_rub} in_stock={card.in_stock}"
                        ),
                        "notes": notes,
                        "reason": (
                            None
                            if healthy
                            else (
                                "no_prices"
                                if card.price_rub is None
                                else ("title_missing" if not card.title else "unhealthy")
                            )
                        ),
                    }
                )
            except Exception as exc:
                err_entry = R.selfcheck_error_entry(exc, baseline=probe_id)
                err_entry["detail"] = _redact(str(exc))[:200]
                checks["card"] = LentaSelfcheckEntry.model_validate(err_entry)
        else:
            checks["card"] = LentaSelfcheckEntry.model_validate(
                {
                    "state": "inconclusive",
                    "detail": "skipped: search returned no product ID to probe",
                    "notes": ["card probe depends on a live ID from search"],
                    "reason": "skipped",
                }
            )
    finally:
        _BYPASS_CACHE.reset(token)

    states = {entry.state for entry in checks.values()}
    if "drift" in states:
        status = "drift_detected"
    elif states == {"healthy"}:
        status = "success"
    else:
        status = "inconclusive"

    try:
        tool_count = len(await mcp.list_tools())
    except Exception:
        tool_count = 0

    log_event("lenta_selfcheck.done", status=status, checks=len(checks))
    return LentaSelfcheckResponse(
        status=status,
        checks=checks,
        server_version=SERVER_VERSION,
        server_started_at=SERVER_STARTED_AT,
        process_id=os.getpid(),
        config_loaded=True,
        tool_count=tool_count,
        cache_stats=_cache.stats.as_dict(),
    )


# END_BLOCK_SELFCHECK

apply_compact_output_schemas(mcp)
register_reference_resources(mcp)

if __name__ == "__main__":
    mcp.run(transport="stdio")
