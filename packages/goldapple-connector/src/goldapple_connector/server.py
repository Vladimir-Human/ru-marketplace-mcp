"""Gold Apple (goldapple.ru) MCP connector.

Gold Apple gates plain HTTPS behind a JS device-check interstitial
(«Gold Apple — checking device», HTTP 200 ~19.6 KB) and returns HTTP 403
(457 B nginx ``#c8df34`` HTML) to anonymous API calls. Inside the operator's
Chrome over CDP (Tier 2 — zero login required, zero CAPTCHA), same-origin GET
requests against Gold Apple's public web API answer clean JSON:
  * ``GET /front/api/search/autocomplete?locale=ru&query=...&cityId=...&regionId=...``
    (top matching beauty products with everyday/sale/loyalty prices, ratings & stock)
  * ``GET /front/api/catalog/product-card/base?locale=ru&itemId=...&cityId=...``
    (full product card with all shade/volume variants, prices, stock, description & specs)

Beauty data-truth invariants (verified live 2026-12-04):
  * ``price_rub`` is ALWAYS the everyday price WITHOUT a loyalty card; conditional
    Gold Apple loyalty-card discounts stay strictly in ``card_price_rub`` (even
    where upstream places loyalty into ``actual`` on autocomplete or into ``old``
    under ``viewOptions.type == "bestLoyalty"`` on product cards).
  * Out-of-stock (``inStock=false``), zero, or missing prices are ``None`` — never ``0``.
  * Zero-query Diginetica fallback recommendations on unmatched search queries are
    detected and returned as an honest empty result with ``info:no_results``.
  * Burst requests (> ~4 rapid calls) can trigger nginx 403; ``min_gap`` defaults
    to ``4.0s`` and HTTP 429 records shared ``host_cooldowns()``.

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC.
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose read-only Gold Apple beauty search, product cards and CLI-only tri-state selfcheck over Chrome CDP in-page JSON API.
# SCOPE: Paced CDP open_page + UTF-8 byte-capped in-page fetch, host cooldown propagation, loyalty separation, validated TTL cache and FastMCP wiring.
# DEPENDS: FastMCP; mcp_core CDP/cache/errors/http/kit/logging/output_schema/pacing/redact/resilience/resources; parser; models_output; settings; shape_reference.
# LINKS: M-GOLDAPPLE; M-GOLDAPPLE-PARSER; M-CHROME-CDP; M-KIT; R-GOLDAPPLE-CONNECTOR; R-NO-FABRICATION; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; R-NAV-HOSTS.invariant.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _polite_wait: Space Gold Apple CDP requests via mcp_core.kit.polite_wait.
# _check_cooldown / _mark_cdp_ok: Enforce shared 429 host cooldowns and recover pacer on clean 200.
# _cdp_fetch_json: Open goldapple.ru in Chrome CDP, wait passively past device check, run UTF-8 byte-capped GET fetch.
# _classify_response: Map HTTP 404/429/403/5xx, device checks, body-cap breaches and bad JSON to typed ToolErrors.
# _validate_search_items: Validate search items while keeping all-OOS and loyalty-only pages healthy with info: notes.
# goldapple_search: Search Gold Apple beauty catalog via in-page /front/api/search/autocomplete with zero-fallback guard.
# goldapple_card: Fetch one Gold Apple product card with variants and strict itemId verification.
# goldapple_selfcheck: CLI-only uncached tri-state drift canary chaining search -> card and gating on R.price_gate.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import datetime
import json
import logging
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
from mcp_core.http import parse_retry_after
from mcp_core.kit import bounded_attempt, polite_wait
from mcp_core.logging import log_event
from mcp_core.output_schema import apply_compact_output_schemas
from mcp_core.pacing import Pacer, host_cooldowns
from mcp_core.redact import redact_error_text as _redact
from mcp_core.resources import register_reference_resources
from pydantic import Field

from goldapple_connector import parser
from goldapple_connector.models_output import (
    GoldappleCardResponse,
    GoldappleSearchItemOut,
    GoldappleSearchResponse,
    GoldappleSelfcheckCheckOut,
    GoldappleSelfcheckResponse,
    MetaOut,
)
from goldapple_connector.settings import get_settings
from goldapple_connector.shape_reference import CARD_REQUIRED_KEYS, SEARCH_REQUIRED_FAMILIES

# START_BLOCK_RUNTIME_STATE
_settings = get_settings()

SERVER_VERSION = "2.12.0"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

PAGE_HOSTS = parser.PAGE_HOSTS
ALLOWED_HOSTS = parser.ALLOWED_HOSTS
SITE_BASE = parser.SITE_BASE
HOME_URL = f"{SITE_BASE}/"
_COOLDOWN_HOST = "goldapple.ru"
_DEFAULT_429_COOLDOWN_S = 30.0

MAX_BODY_BYTES = _settings.max_body_bytes
TIMEOUT = _settings.timeout
_min_gap = _settings.min_gap

# Transport only: wait passively for Gold Apple's JS device check to settle,
# then execute a same-origin GET fetch with a strict UTF-8 byte cap
# (``new TextEncoder().encode(text).length > maxBytes``).
_INPAGE_FETCH_JS = """async ([apiPath, maxBytes, sessionWaitMs]) => {
    const deadline = Date.now() + (sessionWaitMs || 6000);
    while (Date.now() < deadline) {
        const title = (document.title || '').toLowerCase();
        const ready = document.readyState !== 'loading';
        if (ready && !title.includes('checking device')) break;
        await new Promise((resolve) => setTimeout(resolve, 250));
    }
    const finalTitle = (document.title || '').toLowerCase();
    if (finalTitle.includes('checking device')) {
        return JSON.stringify({
            status: 403,
            body: document.title || 'Gold Apple — checking device',
            contentType: 'text/html',
            retryAfter: null,
            checkingDevice: true,
        });
    }
    const resp = await fetch(apiPath, {
        method: 'GET',
        credentials: 'include',
        headers: {'accept': 'application/json, text/plain, */*'},
    });
    const retryAfter = resp.headers.get('retry-after');
    const contentType = resp.headers.get('content-type') || '';
    if (resp.body && resp.body.getReader) {
        const reader = resp.body.getReader();
        let total = 0;
        const chunks = [];
        while (true) {
            const {done, value} = await reader.read();
            if (done) break;
            total += value.length;
            if (total > maxBytes) {
                try { await reader.cancel(); } catch (_) {}
                return JSON.stringify({
                    status: 599,
                    body: 'BODY_CAP_EXCEEDED',
                    contentType,
                    retryAfter: null,
                    checkingDevice: false,
                });
            }
            chunks.push(value);
        }
        const buf = new Uint8Array(total);
        let off = 0;
        for (const chunk of chunks) { buf.set(chunk, off); off += chunk.length; }
        const text = new TextDecoder().decode(buf);
        if (new TextEncoder().encode(text).length > maxBytes) {
            return JSON.stringify({
                status: 599,
                body: 'BODY_CAP_EXCEEDED',
                contentType,
                retryAfter: null,
                checkingDevice: false,
            });
        }
        return JSON.stringify({status: resp.status, body: text, contentType, retryAfter, checkingDevice: false});
    }
    const text = await resp.text();
    if (new TextEncoder().encode(text).length > maxBytes) {
        return JSON.stringify({
            status: 599,
            body: 'BODY_CAP_EXCEEDED',
            contentType,
            retryAfter: null,
            checkingDevice: false,
        });
    }
    return JSON.stringify({status: resp.status, body: text, contentType, retryAfter, checkingDevice: false});
}"""

mcp = FastMCP(
    name="goldapple-connector",
    version=SERVER_VERSION,
    instructions=(
        "Gold Apple (goldapple.ru) beauty, perfume and cosmetics catalog: search and product cards "
        "via same-origin /front/api GET JSON inside the operator's Chrome over CDP (no login required). "
        "Everyday price_rub stays strictly separate from conditional loyalty-card card_price_rub. "
        "Every tool's full field list and error codes are MCP resources "
        "(`guide://<source>/<tool>`); all error codes together are `marketplace://errors`."
    ),
)

_cache: TTLCache[dict[str, Any]] = TTLCache(ttl_s=_settings.cache_ttl, max_entries=128)
_pacer = Pacer(_min_gap)
_cdp_lock = asyncio.Lock()
_BYPASS_CACHE: ContextVar[bool] = ContextVar("_goldapple_bypass_cache", default=False)
# END_BLOCK_RUNTIME_STATE


# START_BLOCK_CDP_TRANSPORT
async def _polite_wait() -> None:
    """Space Gold Apple CDP requests via ``_min_gap`` (kept as a module seam)."""
    await polite_wait(_pacer, _min_gap)


def _check_cooldown() -> None:
    """Fast-fail before CDP navigation when a shared 429 host cooldown is active."""
    entry = host_cooldowns().active(_COOLDOWN_HOST)
    if entry is not None and entry.remaining_s > 0.0:
        raise_tool_error(RateLimitedError("goldapple", retry_after_s=round(entry.remaining_s, 1)))


def _mark_cdp_ok() -> None:
    """Reset consecutive refusals and clear host cooldown on clean 200 JSON."""
    _pacer.record_success()
    host_cooldowns().clear(_COOLDOWN_HOST)


def _record_429(raw_retry_after: object) -> None:
    _pacer.record_refusal()
    parsed = parse_retry_after(raw_retry_after if isinstance(raw_retry_after, str) else None)
    delay = parsed if (parsed is not None and parsed > 0.0) else _DEFAULT_429_COOLDOWN_S
    host_cooldowns().record(_COOLDOWN_HOST, delay, reason="rate_limited", status_code=429)
    raise_tool_error(RateLimitedError("goldapple", retry_after_s=delay))


# START_CONTRACT: _cdp_fetch_json
# PURPOSE: Open goldapple.ru over CDP, wait past device check, and run one UTF-8 byte-capped same-origin GET fetch.
# INPUTS: Same-origin /front/api/... path, operation label, optional FastMCP Context.
# OUTPUTS: (http_status, body_text, checking_device) tuple; raises typed ToolError on CDP/429/timeout/policy faults.
# SIDE_EFFECTS: Checks cooldowns, acquires _cdp_lock, waits on pacer, opens/closes one Chrome CDP tab.
# END_CONTRACT: _cdp_fetch_json
async def _cdp_fetch_json(api_path: str, label: str, ctx: Context | None = None) -> tuple[int, str, bool]:
    """Run one paced in-page GET ``fetch()`` on ``goldapple.ru`` over CDP."""
    _ = ctx
    _check_cooldown()

    from mcp_core.transport import chrome_cdp

    async with _cdp_lock:
        _check_cooldown()
        await _polite_wait()
        log_event(f"{label}.cdp", path=api_path[:120], level=logging.DEBUG, logger_name=__name__)

        async def _attempt() -> Any:
            async with chrome_cdp.open_page(
                HOME_URL,
                wait_ms=2_500,
                allowed_hosts=ALLOWED_HOSTS,
                wait_for_dom_parsed=True,
            ) as page:
                return await page.evaluate(
                    _INPAGE_FETCH_JS,
                    [api_path, MAX_BODY_BYTES, int(_settings.session_wait_s * 1000)],
                )

        try:
            raw = await bounded_attempt(_attempt(), max(1.0, float(TIMEOUT)))
        except ToolError:
            raise
        except chrome_cdp.NavBlocked as exc:
            if exc.status == 429:
                _record_429(getattr(exc, "retry_after", None))
            _pacer.record_refusal()
            if exc.status in (401, 403):
                raise_tool_error(
                    ChallengeRequiredError(
                        f"Gold Apple navigation blocked (HTTP {exc.status}). Open https://goldapple.ru/ "
                        "in the scraping-profile Chrome, wait for the device check to clear, then retry.",
                        provider="goldapple",
                        challenge_type="device_check",
                    )
                )
            raise_tool_error(
                TransportDownError(
                    f"{label}: Gold Apple navigation blocked (HTTP {exc.status})",
                    provider="goldapple",
                    status_code=exc.status,
                )
            )
            raise AssertionError("unreachable") from exc  # pragma: no cover
        except chrome_cdp.NavigationPolicyError as exc:
            raise_tool_error(
                TransportDownError(f"{label}: navigation left allowed goldapple.ru hosts ({exc})", provider="goldapple")
            )
            raise AssertionError("unreachable") from exc  # pragma: no cover
        except TimeoutError as exc:
            raise_tool_error(
                UpstreamTimeoutError(f"{label}: Gold Apple CDP timeout after {TIMEOUT}s", provider="goldapple")
            )
            raise AssertionError("unreachable") from exc  # pragma: no cover

    if not isinstance(raw, str) or not raw.strip():
        raise_tool_error(TransportDownError(f"{label}: empty result from CDP fetch", provider="goldapple"))
    try:
        envelope = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise_tool_error(ParserDriftError(f"{label}: malformed CDP wrapper JSON ({exc.msg})", provider="goldapple"))
        raise AssertionError("unreachable") from exc  # pragma: no cover
    if not isinstance(envelope, dict):
        raise_tool_error(ParserDriftError(f"{label}: CDP wrapper is not a JSON object", provider="goldapple"))

    status = int(envelope.get("status", 0))
    body = str(envelope.get("body", ""))
    checking_device = bool(envelope.get("checkingDevice"))
    if status == 429:
        _record_429(envelope.get("retryAfter"))
    if status == 599 or body == "BODY_CAP_EXCEEDED":
        raise_tool_error(
            TransportDownError(f"{label}: response body exceeded {MAX_BODY_BYTES} bytes", provider="goldapple")
        )
    return status, body, checking_device


def _classify_response(status: int, text: str, checking_device: bool, label: str) -> dict[str, Any]:
    """Map Gold Apple HTTP/CDP statuses and walls onto parsed JSON or typed ToolErrors."""
    if checking_device or parser.looks_like_device_check(text):
        _pacer.record_refusal()
        raise_tool_error(
            ChallengeRequiredError(
                f"{label}: Gold Apple device check did not clear in Chrome (HTTP {status}). "
                "Open https://goldapple.ru/ in the scraping-profile Chrome, then retry.",
                provider="goldapple",
                challenge_type="device_check",
            )
        )
    if status == 404:
        raise_tool_error(NotFoundError(f"{label}: Gold Apple product was not found (HTTP 404).", provider="goldapple"))
    if status == 429:
        _record_429(None)
    if parser.looks_like_waf_403(status, text):
        _pacer.record_refusal()
        raise_tool_error(
            TransportDownError(
                f"{label}: Gold Apple refused this request (HTTP {status} WAF/burst guard); "
                "pause briefly or refresh https://goldapple.ru/ in the scraping Chrome.",
                provider="goldapple",
                status_code=status or 403,
            )
        )
    if status >= 500:
        raise_tool_error(
            TransportDownError(f"{label}: upstream HTTP {status}", provider="goldapple", status_code=status)
        )
    if status != 200:
        raise_tool_error(
            TransportDownError(f"{label}: unexpected HTTP {status}", provider="goldapple", status_code=status)
        )
    if not text.strip():
        raise_tool_error(TransportDownError(f"{label}: empty response body", provider="goldapple"))
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise_tool_error(ParserDriftError(f"{label}: response is not valid JSON ({exc.msg})", provider="goldapple"))
    if not isinstance(data, dict):
        raise_tool_error(ParserDriftError(f"{label}: expected JSON object at top level", provider="goldapple"))
    _mark_cdp_ok()
    return data


# END_BLOCK_CDP_TRANSPORT


# START_BLOCK_VALIDATION
def _effective_validation_row(row: dict[str, Any]) -> dict[str, Any]:
    """Project card_price_rub for structural validation without mutating public output fields."""
    effective = row.get("price_rub") if row.get("price_rub") is not None else row.get("card_price_rub")
    return {
        "title": row.get("title"),
        "price_rub": effective,
        "in_stock": row.get("in_stock"),
        "rating": row.get("rating"),
        "rating_count": row.get("review_count"),
    }


def _validate_search_items(items: list[GoldappleSearchItemOut], raw_envelope: dict[str, Any]) -> list[str]:
    """Validate search rows; keep all-OOS and loyalty-only rows healthy with info: notes."""
    if not items:
        return []
    rows = [it.model_dump() for it in items]
    projected = [_effective_validation_row(row) for row in rows]
    warnings: list[str] = R.validate_items(projected, require_title=True, absent_price=None)
    in_stock_rows = [row for row in projected if row.get("in_stock") is not False]
    if not in_stock_rows:
        warnings.append(f"info:all_out_of_stock: all {len(rows)} returned Gold Apple items are out of stock")
    else:
        existing_codes = {w.split(":")[0] for w in warnings}
        for w in R.validate_items(in_stock_rows, require_title=False, absent_price="no_prices_on_page"):
            if w.split(":")[0] not in existing_codes:
                warnings.append(w)
        oos_cnt = len(rows) - len(in_stock_rows)
        if oos_cnt:
            warnings.append(f"info:oos_items: {oos_cnt}/{len(rows)} items are out of stock (prices cleared to None)")
    loyalty_only = sum(1 for row in rows if row.get("price_rub") is None and row.get("card_price_rub") is not None)
    if loyalty_only:
        warnings.append(
            f"info:loyalty_card_prices: {loyalty_only}/{len(rows)} items quote only a conditional "
            "Gold Apple loyalty-card price (price_rub=None; see card_price_rub)"
        )
    drift = R.shape_drift_warning(raw_envelope, SEARCH_REQUIRED_FAMILIES, source="goldapple_search")
    if drift:
        warnings.append(drift)
    return R.bound_warnings(warnings)


# END_BLOCK_VALIDATION


# START_BLOCK_MCP_TOOLS
@mcp.tool(
    name="goldapple_search",
    annotations=ToolAnnotations(
        title="Gold Apple Beauty Search",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def goldapple_search(
    query: Annotated[
        str,
        Field(
            min_length=1,
            max_length=200,
            description="Beauty/cosmetics search text, e.g. 'тушь vivienne sabo', 'dior sauvage', 'la roche posay'",
        ),
    ],
    limit: Annotated[
        int,
        Field(
            default=10, ge=1, le=20, description="Maximum items to return (autocomplete returns up to 10 top items)."
        ),
    ] = 10,
    ctx: Context | None = None,
) -> GoldappleSearchResponse:
    """Search Gold Apple (goldapple.ru) beauty catalog via Chrome CDP in-page GET API.

    Uses Gold Apple's public same-origin ``/front/api/search/autocomplete`` JSON
    (up to 10 top matching items per query; full POST ``search-products`` is
    WAF-blocked in CDP). Everyday ``price_rub`` stays strictly separate from
    conditional loyalty-card ``card_price_rub``. Zero-match fallback
    recommendations are filtered out and returned as count=0 with ``info:no_results``.
    Missing or OOS prices are None — never 0.

    Full field list and error codes: `guide://goldapple/goldapple_search`.
    """
    log_event("goldapple_search.start", query=query[:60], limit=limit)
    try:
        cleaned = query.strip()
        if not cleaned:
            raise_tool_error(BadRequestError("query must contain non-whitespace characters"))
        city_id = parser.validate_city_id(_settings.city_id)
        api_path = parser.build_search_api_path(cleaned, city_id=city_id)
        cache_key = f"search:{city_id}:{cleaned.lower()}"
        bypass = _BYPASS_CACHE.get()
        cached = None if bypass else _cache.get(cache_key)
        if cached is not None:
            envelope, tier = cached, "cache"
        else:
            status, body, checking = await _cdp_fetch_json(api_path, "goldapple_search", ctx=ctx)
            envelope = _classify_response(status, body, checking, "goldapple_search")
            tier = "cdp"

        try:
            items_all, suggestions, zero_fallback = parser.parse_search_payload(envelope, query=cleaned)
        except ValueError as exc:
            raise_tool_error(ParserDriftError(f"goldapple_search: {exc}", provider="goldapple"))

        items = items_all[:limit]
        warnings: list[str] = []
        if not items:
            note = (
                f"info:no_results: Gold Apple returned only unrelated zero-query fallback items for {cleaned!r}"
                if zero_fallback
                else f"info:no_results: Gold Apple found no products for {cleaned!r}"
            )
            warnings.append(note)
        else:
            warnings.extend(_validate_search_items(items, envelope))

        result = GoldappleSearchResponse(
            query=cleaned,
            tier_used=tier,
            count=len(items),
            items=items,
            suggestions=suggestions,
        )
        attached = R.attach_meta(
            result.model_dump(by_alias=True, exclude={"meta"}),
            R.bound_warnings(warnings),
            source="goldapple_search",
        )
        result.meta = MetaOut(**attached["_meta"])
        if tier == "cdp" and not bypass and result.meta.healthy:
            _cache.set(cache_key, envelope)
        return result
    except ToolError:
        raise
    except Exception as exc:
        log_event("goldapple_search.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"goldapple_search failed: {exc}"), provider="goldapple")


@mcp.tool(
    name="goldapple_card",
    annotations=ToolAnnotations(
        title="Gold Apple Product Card",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def goldapple_card(
    item_id_or_url: Annotated[
        str,
        Field(
            min_length=1,
            max_length=400,
            description=(
                "Gold Apple numeric SKU itemId (6..15 digits, e.g. '3216800006' or '19000470510') or "
                "full https://goldapple.ru/<itemId>-<slug> URL"
            ),
        ),
    ],
    ctx: Context | None = None,
) -> GoldappleCardResponse:
    """Fetch one Gold Apple (goldapple.ru) product card with shade/volume variants over Chrome CDP.

    Input is strictly host-, port- and shape-validated before any browser call.
    Everyday ``price_rub`` never mixes conditional Gold Apple loyalty-card
    prices (kept strictly in ``card_price_rub``). Missing or OOS prices are
    None — never 0. Returned itemId is strictly verified against the requested ID.

    Full field list and error codes: `guide://goldapple/goldapple_card`.
    """
    log_event("goldapple_card.start", input=item_id_or_url[:80])
    try:
        item_id = parser.extract_item_id(item_id_or_url)
        if item_id is None:
            raise_tool_error(
                BadRequestError(
                    f"could not extract a Gold Apple itemId from {item_id_or_url!r}; "
                    "pass a numeric SKU (6..15 digits, e.g. '3216800006') or a https://goldapple.ru/<id>-<slug> URL"
                )
            )
        city_id = parser.validate_city_id(_settings.city_id)
        api_path = parser.build_card_api_path(item_id, city_id=city_id)
        cache_key = f"card:{city_id}:{item_id}"
        bypass = _BYPASS_CACHE.get()
        cached = None if bypass else _cache.get(cache_key)
        if cached is not None:
            envelope, tier = cached, "cache"
        else:
            status, body, checking = await _cdp_fetch_json(api_path, "goldapple_card", ctx=ctx)
            envelope = _classify_response(status, body, checking, "goldapple_card")
            tier = "cdp"

        data_obj = envelope.get("data")
        if not isinstance(data_obj, dict) or any(key not in data_obj for key in CARD_REQUIRED_KEYS):
            raise_tool_error(
                ParserDriftError(
                    f"goldapple_card: product-card/base payload missing required keys for itemId={item_id}",
                    provider="goldapple",
                )
            )
        try:
            result, card_warnings = parser.parse_card_payload(envelope, requested_id=item_id, tier=tier)
        except ValueError as exc:
            _cache.invalidate(cache_key)
            raise_tool_error(ParserDriftError(f"goldapple_card: {exc}", provider="goldapple"))

        card_dict = result.model_dump(by_alias=True, exclude={"meta"})
        warnings = R.bound_warnings(
            [*R.validate_offer(_effective_validation_row(card_dict), require_title=True), *card_warnings]
        )
        attached = R.attach_meta(card_dict, warnings, source="goldapple_card")
        result.meta = MetaOut(**attached["_meta"])
        if tier == "cdp" and not bypass and result.meta.healthy:
            _cache.set(cache_key, envelope)
        return result
    except ToolError:
        raise
    except Exception as exc:
        log_event("goldapple_card.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"goldapple_card failed: {exc}"), provider="goldapple")


# END_BLOCK_MCP_TOOLS


# START_BLOCK_SELFCHECK
# CLI-only drift canary: ``marketplace-mcp doctor`` imports and calls
# goldapple_selfcheck() directly. Deliberately NOT registered as an MCP tool.
async def goldapple_selfcheck(ctx: Context | None = None) -> GoldappleSelfcheckResponse:
    """Uncached tri-state drift canary chaining Gold Apple search into card over CDP."""
    log_event("goldapple_selfcheck.start")
    checks: dict[str, GoldappleSelfcheckCheckOut] = {}
    probe_id: str | None = None

    token = _BYPASS_CACHE.set(True)
    try:
        try:
            search = await goldapple_search(query=_settings.selfcheck_query, limit=5, ctx=ctx)
            if not search.items and any(w.startswith("info:no_results") for w in search.meta.warnings):
                checks["search"] = GoldappleSelfcheckCheckOut.model_validate(
                    R.selfcheck_entry(
                        "inconclusive",
                        baseline="cdp-autocomplete-v1",
                        reason="baseline_gone",
                        notes=[f"canary query {_settings.selfcheck_query!r} returned zero matches"],
                    )
                )
            else:
                priced = [it for it in search.items if it.price_rub is not None]
                reason = R.price_gate(len(search.items), len(priced))
                if reason is None and not search.meta.healthy:
                    reason = "unhealthy"
                healthy = bool(search.items) and bool(priced) and search.meta.healthy
                checks["search"] = GoldappleSelfcheckCheckOut.model_validate(
                    R.selfcheck_entry(
                        "healthy" if healthy else "drift",
                        baseline="cdp-autocomplete-v1",
                        reason=reason,
                        priced=len(priced),
                        notes=(
                            [f"{search.count} items extracted, {len(priced)} priced"]
                            if healthy
                            else (list(search.meta.warnings) or ["search parsed without everyday priced items"])
                        ),
                    )
                )
                probe_id = next((it.item_id for it in priced if it.item_id and it.in_stock is not False), None)
        except Exception as exc:
            err = R.selfcheck_error_entry(exc, baseline="cdp-autocomplete-v1")
            checks["search"] = GoldappleSelfcheckCheckOut.model_validate(err)

        if probe_id:
            try:
                card = await goldapple_card(item_id_or_url=probe_id, ctx=ctx)
                healthy = bool(card.title) and card.price_rub is not None and card.meta.healthy
                checks["card"] = GoldappleSelfcheckCheckOut.model_validate(
                    R.selfcheck_entry(
                        "healthy" if healthy else "drift",
                        baseline=f"cdp-card:{probe_id}",
                        reason=None if healthy else ("no_prices" if card.price_rub is None else "parse_smoke_failed"),
                        priced=1 if card.price_rub is not None else 0,
                        notes=(
                            [f"card {probe_id} parsed with everyday price {card.price_rub}"]
                            if healthy
                            else (list(card.meta.warnings) or ["card missing title or everyday price"])
                        ),
                    )
                )
            except Exception as exc:
                err = R.selfcheck_error_entry(exc, baseline=f"cdp-card:{probe_id}")
                checks["card"] = GoldappleSelfcheckCheckOut.model_validate(err)
        else:
            checks["card"] = GoldappleSelfcheckCheckOut.model_validate(
                R.selfcheck_entry(
                    "inconclusive",
                    baseline="cdp-card",
                    reason="skipped",
                    notes=["card probe depends on a priced live itemId from search"],
                )
            )
    finally:
        _BYPASS_CACHE.reset(token)

    result_dict = R.selfcheck_result(
        "goldapple",
        {k: v.model_dump() for k, v in checks.items()},
        required=("search", "card"),
        server_version=SERVER_VERSION,
        server_started_at=SERVER_STARTED_AT,
        process_id=os.getpid(),
    )
    log_event("goldapple_selfcheck.done", status=result_dict["status"])
    return GoldappleSelfcheckResponse(**result_dict)


# END_BLOCK_SELFCHECK

apply_compact_output_schemas(mcp)
register_reference_resources(mcp)
