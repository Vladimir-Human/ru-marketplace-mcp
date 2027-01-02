"""Yandex Lavka (lavka.yandex.ru) MCP connector.

Reads Yandex Lavka grocery catalog search and product cards over plain anonymous
Tier-1 HTTPS using Lavka's storefront JSON endpoints (verified live 2026-12-04):
  - ``GET  https://lavka.yandex.ru/`` — anonymous CSRF & guest-cookie bootstrap
  - ``POST https://lavka.yandex.ru/api/v1/providers/search/v3/lavka`` — text search
  - ``POST https://lavka.yandex.ru/api/v1/providers/v1/product`` — product detail card

Location & privacy: uses only public central Moscow coordinates (Tverskaya Square
``55.7602, 37.6085``, configurable via ``LAVKA_LAT`` / ``LAVKA_LON``); never uses
personal addresses, Yandex ID login, or account cookies.

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC.
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose read-only Yandex Lavka grocery search, product cards and CLI-only tri-state selfcheck over Tier-1 HTTPS.
# SCOPE: Paced bounded HTTPS JSON reads, host cooldowns, SmartCaptcha classification, validated TTL caching, FastMCP wiring.
# DEPENDS: FastMCP; httpx; mcp_core grocery_location/cache/errors/http/kit/logging/output_schema/pacing/redact/resilience/resources/transport; parser; models_output; settings; shape_reference.
# LINKS: M-LAVKA; M-LAVKA-PARSER; M-HTTP-TIER; M-PACING; M-RESILIENCE; R-LAVKA-CONNECTOR; R-NO-FABRICATION; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; R-NO-PERSONAL-DATA; R-GROCERY-LOCATION.routing; R-GROCERY-LOCATION.privacy.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _polite_wait: Enforce Lavka live pacing floor via mcp_core.kit.polite_wait.
# _check_cooldown: Fast-fail when lavka.yandex.ru has an active host cooldown.
# _bootstrap_session: Acquire anonymous CSRF tokens and guest cookies from GET https://lavka.yandex.ru/.
# _post_json: Execute one paced, capped, retry-bounded HTTPS POST with SmartCaptcha/429/cooldown handling.
# lavka_search: Read the request-local search point and scope the in-memory cache to its exact value.
# Cache admission: Evict malformed cache hits, never the last valid response on a failed refresh.
# lavka_card: Public MCP tool for single Yandex Lavka product card with strict ID/slug verification and nutrition facts.
# lavka_selfcheck: Uncached tri-state CLI canary chaining search into card and gated on R.price_gate.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import time
from typing import Annotated, Any

import httpx
from fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations
from mcp_core import resilience as R
from mcp_core.cache import TTLCache
from mcp_core.errors import (
    BadRequestError,
    ChallengeRequiredError,
    ConnectorError,
    ErrorCode,
    NotFoundError,
    ParserDriftError,
    RateLimitedError,
    ToolError,
    TransportDownError,
    UpstreamTimeoutError,
    raise_tool_error,
    raise_tool_error_from,
)
from mcp_core.grocery_location import current_location
from mcp_core.http import parse_retry_after
from mcp_core.kit import polite_wait
from mcp_core.logging import log_event
from mcp_core.output_schema import apply_compact_output_schemas
from mcp_core.pacing import Pacer, host_cooldowns
from mcp_core.redact import redact_error_text as _redact
from mcp_core.resources import register_reference_resources
from mcp_core.transport import (
    DEFAULT_USER_AGENT,
    RETRYABLE_STATUSES,
    BodyTooLargeError,
    build_client,
    proxy_from_env,
    read_capped_text,
)
from pydantic import Field

from lavka_connector import parser
from lavka_connector.models_output import (
    LavkaCardResponse,
    LavkaSearchResponse,
    LavkaSelfcheckResponse,
    MetaOut,
)
from lavka_connector.settings import DEFAULT_MOSCOW_LAT, DEFAULT_MOSCOW_LON, get_settings
from lavka_connector.shape_reference import (
    CARD_REQUIRED_KEYS,
    CARD_SHAPE_REFERENCE,
    SEARCH_REQUIRED_KEYS,
    SEARCH_SHAPE_REFERENCE,
)

# START_BLOCK_RUNTIME_STATE
_settings = get_settings()

SERVER_VERSION = "3.1.2"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

ALLOWED_HOSTS = parser.ALLOWED_HOSTS
SITE_BASE = parser.SITE_BASE
API_HOST = parser.API_HOST
SEARCH_API_URL = f"{SITE_BASE}/api/v1/providers/search/v3/lavka"
PRODUCT_API_URL = f"{SITE_BASE}/api/v1/providers/v1/product"

_min_gap = _settings.min_gap
_pacer = Pacer(_min_gap)
_cache: TTLCache[Any] = TTLCache(ttl_s=_settings.cache_ttl, max_entries=256)
_session_lock = asyncio.Lock()
_csrf_state: dict[str, Any] = {"ap": "", "bff": "", "cookies": {}, "fetched_at": 0.0}

mcp = FastMCP(
    name="lavka-connector",
    version=SERVER_VERSION,
    instructions=(
        "Yandex Lavka (lavka.yandex.ru) express grocery catalog: search and product cards over "
        "anonymous HTTPS at public central Moscow coordinates (configurable via LAVKA_LAT/LAVKA_LON). "
        "price_rub is strictly the regular everyday price — conditional first-order promos stay in "
        "first_order_price_rub and Yandex Plus/Pay prices stay in plus_price_rub. Missing or out-of-stock "
        "prices are None, never 0. Every tool's full field list and error codes are MCP resources "
        "(`guide://<source>/<tool>`); all error codes together are `marketplace://errors`."
    ),
)
# END_BLOCK_RUNTIME_STATE


# START_BLOCK_HTTP_TRANSPORT
def _proxy() -> str | None:
    return (_settings.proxy.get_secret_value() or "").strip() or proxy_from_env("LAVKA_PROXY")


async def _polite_wait() -> None:
    """Space Yandex Lavka HTTP calls via _min_gap (module-level test seam)."""
    await polite_wait(_pacer, _min_gap)


def _check_cooldown() -> None:
    """Fast-fail when lavka.yandex.ru has an active rate-limit cooldown."""
    entry = host_cooldowns().active(API_HOST)
    if entry is not None:
        raise_tool_error(RateLimitedError("lavka", retry_after_s=entry.remaining_s))


def _record_429(headers: Any) -> float:
    raw_ra = headers.get("retry-after") if headers is not None and hasattr(headers, "get") else None
    delay = parse_retry_after(raw_ra if isinstance(raw_ra, str) else None)
    cooldown_s = delay if (delay is not None and delay > 0) else 30.0
    host_cooldowns().record(API_HOST, cooldown_s, reason="rate_limited", status_code=429)
    _pacer.record_refusal()
    return cooldown_s


def _invalidate_csrf() -> None:
    _csrf_state["ap"] = ""
    _csrf_state["bff"] = ""
    _csrf_state["cookies"] = {}
    _csrf_state["fetched_at"] = 0.0


async def _bootstrap_session(*, force: bool = False) -> tuple[str, str, dict[str, str]]:
    """Obtain anonymous CSRF tokens and guest cookies from GET https://lavka.yandex.ru/."""
    async with _session_lock:
        age = time.monotonic() - float(_csrf_state["fetched_at"])
        if not force and _csrf_state["ap"] and _csrf_state["bff"] and age < _settings.csrf_ttl:
            return str(_csrf_state["ap"]), str(_csrf_state["bff"]), dict(_csrf_state["cookies"])

        _check_cooldown()
        headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "ru-RU,ru;q=0.9",
        }
        client = build_client(timeout_s=_settings.timeout, headers=headers, proxy=_proxy())
        async with client:
            await _polite_wait()
            try:
                req = client.build_request("GET", f"{SITE_BASE}/")
                resp = await client.send(req, stream=True)
                try:
                    cap = min(_settings.max_body_bytes, 2 * 1024 * 1024)
                    html = await read_capped_text(resp, cap)
                    status = resp.status_code
                    resp_headers = dict(resp.headers)
                    cookies = dict(resp.cookies)
                finally:
                    await resp.aclose()
            except BodyTooLargeError as exc:
                raise_tool_error(TransportDownError(f"lavka_bootstrap: {exc}", provider="lavka"))
            except httpx.TimeoutException as exc:
                raise_tool_error(UpstreamTimeoutError(f"lavka_bootstrap: {_redact(str(exc))}", provider="lavka"))
            except httpx.TransportError as exc:
                detail = _redact(str(exc)).strip() or "(no message)"
                raise_tool_error(
                    TransportDownError(f"lavka_bootstrap: {type(exc).__name__}: {detail}", provider="lavka")
                )

        if status == 429:
            cooldown_s = _record_429(resp_headers)
            raise_tool_error(RateLimitedError("lavka", retry_after_s=cooldown_s))
        if sc_reason := parser.detect_smartcaptcha(status, resp_headers, html, url=f"{SITE_BASE}/"):
            _pacer.record_refusal()
            raise_tool_error(
                ChallengeRequiredError(
                    f"Yandex Lavka requested SmartCaptcha verification ({sc_reason}).",
                    provider="lavka",
                    challenge_type="smartcaptcha",
                )
            )
        if status != 200:
            raise_tool_error(
                TransportDownError(f"lavka_bootstrap: upstream HTTP {status}", provider="lavka", status_code=status)
            )

        try:
            ap, bff = parser.extract_csrf_tokens(html)
        except parser.GuestBootstrapUnavailable:
            # The storefront returned 200, not 401. Stop before any catalog request.
            raise_tool_error(
                ConnectorError(
                    ErrorCode.AUTH_MISSING,
                    "lavka_bootstrap: storefront returned an empty anonymous guest credential; catalog not requested",
                    provider="lavka",
                )
            )
        if not ap or not bff:
            raise_tool_error(
                ParserDriftError(
                    "lavka_bootstrap: missing, empty or mistyped anonymous bootstrap fields in #__page_props__-data",
                    provider="lavka",
                )
            )
        _pacer.record_success()
        host_cooldowns().clear(API_HOST)
        _csrf_state["ap"] = ap
        _csrf_state["bff"] = bff
        _csrf_state["cookies"] = cookies
        _csrf_state["fetched_at"] = time.monotonic()
        return ap, bff, dict(cookies)


def _is_csrf_error(status: int, body: str) -> bool:
    if status != 401:
        return False
    lowered = body.lower()
    return "csrf" in lowered or "invalid_csrf_token" in lowered


def _is_not_found_body(status: int, body: str) -> bool:
    if status != 404:
        return False
    lowered = body.lower()
    return "product_not_found" in lowered or "cannot find product" in lowered


async def _send_post_once(
    url: str,
    label: str,
    body: dict[str, Any],
    *,
    ap_token: str,
    bff_token: str,
    cookies: dict[str, str],
) -> tuple[int, dict[str, str], str]:
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "application/json",
        "Accept-Language": "ru-RU,ru;q=0.9",
        "Content-Type": "application/json",
        "Origin": SITE_BASE,
        "Referer": f"{SITE_BASE}/",
        "X-Lavka-Web-Locale": "ru-RU",
        "X-Lavka-Web-City": "213",
        "X-Csrf-Token": ap_token,
        "X-Csrf-Token-Bff": bff_token,
    }
    retries = _settings.net_retries
    backoff_s = _settings.net_backoff_s
    max_bytes = _settings.max_body_bytes
    client = build_client(timeout_s=_settings.timeout, headers=headers, proxy=_proxy())
    status = 0
    resp_headers: dict[str, str] = {}
    text = ""
    async with client:
        client.cookies.update(cookies)
        for attempt in range(retries + 1):
            _check_cooldown()
            await _polite_wait()
            try:
                req = client.build_request("POST", url, json=body)
                resp = await client.send(req, stream=True)
                try:
                    cap = min(max_bytes, 64_000) if resp.status_code >= 400 else max_bytes
                    text = await read_capped_text(resp, cap)
                    status = resp.status_code
                    resp_headers = dict(resp.headers)
                finally:
                    await resp.aclose()
            except BodyTooLargeError as exc:
                raise_tool_error(TransportDownError(f"{label}: {exc}", provider="lavka"))
            except httpx.TimeoutException as exc:
                if attempt < retries:
                    await asyncio.sleep(backoff_s * (2**attempt))
                    continue
                raise_tool_error(UpstreamTimeoutError(f"{label}: {type(exc).__name__}", provider="lavka"))
            except httpx.TransportError as exc:
                if attempt < retries:
                    await asyncio.sleep(backoff_s * (2**attempt))
                    continue
                raise_tool_error(TransportDownError(f"{label}: {type(exc).__name__}", provider="lavka"))

            if status in RETRYABLE_STATUSES and attempt < retries:
                await asyncio.sleep(backoff_s * (2**attempt))
                continue
            break
    return status, resp_headers, text


async def _post_json(url: str, label: str, body: dict[str, Any]) -> Any:
    """Execute one paced, bounded HTTPS POST against Lavka JSON API with CSRF refresh and SmartCaptcha/429 guards."""
    log_event(f"{label}: POST {url}", level=logging.DEBUG, logger_name=__name__)
    _check_cooldown()
    ap, bff, cookies = await _bootstrap_session(force=False)
    status, resp_headers, text = await _send_post_once(url, label, body, ap_token=ap, bff_token=bff, cookies=cookies)
    if _is_csrf_error(status, text):
        _invalidate_csrf()
        ap, bff, cookies = await _bootstrap_session(force=True)
        status, resp_headers, text = await _send_post_once(
            url, label, body, ap_token=ap, bff_token=bff, cookies=cookies
        )

    if status == 429:
        cooldown_s = _record_429(resp_headers)
        raise_tool_error(RateLimitedError("lavka", retry_after_s=cooldown_s))
    if sc_reason := parser.detect_smartcaptcha(status, resp_headers, text, url=url):
        _pacer.record_refusal()
        raise_tool_error(
            ChallengeRequiredError(
                f"Yandex Lavka requested SmartCaptcha verification ({sc_reason}).",
                provider="lavka",
                challenge_type="smartcaptcha",
            )
        )
    if _is_not_found_body(status, text):
        raise_tool_error(NotFoundError(f"{label}: product not found in Lavka catalog", provider="lavka"))
    if status == 404 and "depot_not_found" in text.lower():
        point = "configured LAVKA_LAT/LAVKA_LON" if current_location().origin == "connector" else "the queried point"
        raise_tool_error(
            TransportDownError(
                f"{label}: Lavka has no delivery depot at {point}",
                provider="lavka",
                status_code=404,
            )
        )
    if status != 200:
        # A rejection may echo the entire request, including the destination. Keep the status, not the body.
        raise_tool_error(TransportDownError(f"{label}: upstream HTTP {status}", provider="lavka", status_code=status))
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise_tool_error(ParserDriftError(f"{label}: response was not valid JSON ({exc})", provider="lavka"))
    _pacer.record_success()
    host_cooldowns().clear(API_HOST)
    return data


# END_BLOCK_HTTP_TRANSPORT


# START_BLOCK_MCP_TOOLS
@mcp.tool(
    name="lavka_search",
    annotations=ToolAnnotations(
        title="Yandex Lavka Search",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def lavka_search(
    query: Annotated[
        str,
        Field(min_length=1, max_length=200, description="Grocery search text, e.g. 'молоко' or 'яблоки'"),
    ],
    limit: Annotated[
        int,
        Field(default=20, ge=1, le=50, description="Maximum number of grocery items to return (1..50)."),
    ] = 20,
    ctx: Context | None = None,
) -> LavkaSearchResponse:
    """Search Yandex Lavka (lavka.yandex.ru) grocery catalog over anonymous HTTPS.

    price_rub is strictly the regular everyday price and is None when absent, out
    of stock, or conditional-only — never 0. Conditional first-order promos stay
    in first_order_price_rub and Yandex Plus/Pay promos stay in plus_price_rub.
    unit_price_rub normalizes everyday price_rub to RUB/kg, RUB/l, or RUB/piece.

    Full field list and error codes: `guide://lavka/lavka_search`.
    """
    _ = ctx
    log_event("lavka_search.start", query=query[:60], limit=limit)
    try:
        cleaned = query.strip()
        if not cleaned:
            raise_tool_error(BadRequestError("query must contain non-whitespace characters"))
        lat, lon = current_location().search_point(
            configured=(_settings.lat, _settings.lon), moscow=(DEFAULT_MOSCOW_LAT, DEFAULT_MOSCOW_LON)
        )
        cache_key = f"search:{cleaned.lower()}:{limit}:{lat}:{lon}"
        cached = _cache.get(cache_key)
        if cached is not None:
            payload, tier = cached, "cache"
        else:
            payload = await _post_json(
                SEARCH_API_URL,
                "lavka_search",
                {
                    "text": cleaned,
                    "productsLimit": limit,
                    "subcategoriesLimit": 0,
                    "position": {"location": [lon, lat]},
                    "isSupermarket": False,
                },
            )
            tier = "http_json"

        try:
            items, warnings, is_empty = parser.parse_search_response(payload, limit=limit)
        except ValueError as exc:
            if tier == "cache":
                _cache.invalidate(cache_key)
            raise_tool_error(ParserDriftError(f"lavka_search: {exc}", provider="lavka"))

        if is_empty:
            result = LavkaSearchResponse(query=cleaned, tier_used=tier, count=0, items=[])
            attached = R.attach_meta(
                result.model_dump(by_alias=True, exclude={"meta"}),
                R.bound_warnings(["info:no_results: Yandex Lavka returned zero grocery matches for this query"]),
                source="lavka_search",
            )
            result.meta = MetaOut(**attached["_meta"])
            if tier == "http_json" and result.meta.healthy:
                _cache.set(cache_key, payload)
            return result

        drift = R.shape_drift_warning(payload, SEARCH_REQUIRED_KEYS, source="lavka_search")
        if drift:
            warnings.append(drift)

        result = LavkaSearchResponse(query=cleaned, tier_used=tier, count=len(items), items=items)
        attached = R.attach_meta(
            result.model_dump(by_alias=True, exclude={"meta"}),
            R.bound_warnings(warnings),
            source="lavka_search",
        )
        result.meta = MetaOut(**attached["_meta"])
        if tier == "http_json" and result.meta.healthy:
            _cache.set(cache_key, payload)
        return result
    except ToolError:
        raise
    except Exception as exc:
        # A transport exception may include the location-bearing request body. Keep the exception class only.
        log_event("lavka_search.error", exc_type=type(exc).__name__)
        raise_tool_error_from(exc, f"lavka_search failed: {type(exc).__name__}", provider="lavka")


@mcp.tool(
    name="lavka_card",
    annotations=ToolAnnotations(
        title="Yandex Lavka Product Card",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def lavka_card(
    product_id_or_url: Annotated[
        str,
        Field(
            min_length=1,
            max_length=400,
            description=(
                "Yandex Lavka product slug (e.g. 'moloko-25percent-prostokvashino-pasterizovannoe-930-millilitre'), "
                "Lavka hex product id, or full https://lavka.yandex.ru/good/<slug> URL."
            ),
        ),
    ],
    ctx: Context | None = None,
) -> LavkaCardResponse:
    """Fetch one Yandex Lavka product card with everyday price, weight, ingredients and nutrition.

    price_rub is strictly the regular everyday price and is None when absent, out
    of stock, or conditional-only — never 0. Conditional first-order promos stay
    in first_order_price_rub and Yandex Plus/Pay promos stay in plus_price_rub.

    Full field list and error codes: `guide://lavka/lavka_card`.
    """
    _ = ctx
    log_event("lavka_card.start", input=product_id_or_url[:80])
    try:
        identifier = parser.extract_product_identifier(product_id_or_url)
        if identifier is None:
            raise_tool_error(
                BadRequestError(
                    f"could not extract a valid Yandex Lavka product slug or ID from {product_id_or_url!r}; "
                    "pass a lavka.yandex.ru /good/<slug> URL, canonical slug, or hex product ID"
                )
            )
        lat, lon = current_location().search_point(
            configured=(_settings.lat, _settings.lon), moscow=(DEFAULT_MOSCOW_LAT, DEFAULT_MOSCOW_LON)
        )
        cache_key = f"card:{identifier}:{lat}:{lon}"
        cached = _cache.get(cache_key)
        if cached is not None:
            payload, tier = cached, "cache"
        else:
            payload = await _post_json(
                PRODUCT_API_URL,
                "lavka_card",
                {
                    "productId": identifier,
                    "position": {"location": [lon, lat]},
                },
            )
            tier = "http_json"

        try:
            card, warnings = parser.parse_card_response(payload, requested_id=identifier, tier=tier)
        except ValueError as exc:
            if tier == "cache":
                _cache.invalidate(cache_key)
            raise_tool_error(ParserDriftError(f"lavka_card: {exc}", provider="lavka"))

        drift = R.shape_drift_warning(payload, CARD_REQUIRED_KEYS, source="lavka_card")
        if drift:
            warnings.append(drift)

        attached = R.attach_meta(
            card.model_dump(by_alias=True, exclude={"meta"}),
            R.bound_warnings(warnings),
            source="lavka_card",
        )
        card.meta = MetaOut(**attached["_meta"])
        if tier == "http_json" and card.meta.healthy:
            _cache.set(cache_key, payload)
        return card
    except ToolError:
        raise
    except Exception as exc:
        log_event("lavka_card.error", exc_type=type(exc).__name__)
        raise_tool_error_from(exc, f"lavka_card failed: {type(exc).__name__}", provider="lavka")


# END_BLOCK_MCP_TOOLS


# START_BLOCK_SELFCHECK
async def _selfcheck_probe_card(live_slug: str | None, baseline: str) -> dict[str, Any]:
    """Run the card half of lavka_selfcheck against a priced live search canary."""
    if live_slug is None:
        return R.selfcheck_entry(
            "inconclusive",
            baseline=baseline,
            reason="upstream_prerequisite_unavailable",
            notes=["search produced no live slug/id to probe card"],
        )
    try:
        card_payload = await _post_json(
            PRODUCT_API_URL,
            "lavka_selfcheck.card",
            {"productId": live_slug, "position": {"location": [_settings.lon, _settings.lat]}},
        )
    except Exception as exc:
        return R.selfcheck_error_entry(exc, baseline=baseline)
    try:
        card, card_warnings = parser.parse_card_response(card_payload, requested_id=live_slug, tier="http_json")
    except ValueError as exc:
        return R.selfcheck_entry("drift", baseline=baseline, reason="parse_smoke_failed", notes=[str(exc)])

    live_sig = R.shape_signature(card_payload)
    drift = R.diff_keys(CARD_SHAPE_REFERENCE, live_sig)
    card_health_warns = R.health_warnings(card_warnings)
    if not card.title:
        return R.selfcheck_entry("drift", baseline=baseline, reason="parse_smoke_failed", notes=["card missing title"])
    if card.is_available is not False and (reason := R.price_gate(1, 1 if card.price_rub is not None else 0)):
        return R.selfcheck_entry(
            "drift",
            baseline=baseline,
            reason=reason,
            priced=0,
            notes=[f"active card {live_slug} has no readable everyday price"],
        )
    if card_health_warns:
        return R.selfcheck_entry(
            "drift",
            baseline=baseline,
            reason="parse_smoke_failed",
            priced=1 if card.price_rub is not None else 0,
            notes=card_health_warns[:5],
        )
    return R.selfcheck_entry(
        "healthy",
        baseline=baseline,
        priced=1 if card.price_rub is not None else 0,
        notes=[f"card {live_slug} parsed"],
        shape_added=drift["added"],
    )


async def lavka_selfcheck(ctx: Context | None = None) -> LavkaSelfcheckResponse:
    """Uncached tri-state CLI canary chaining Lavka search into product card; not an MCP tool."""
    _ = ctx
    log_event("lavka_selfcheck.start")
    checks: dict[str, dict[str, Any]] = {}
    search_baseline = "lavka-v3-search-v1"
    card_baseline = "lavka-v1-product-v1"
    live_slug: str | None = None

    try:
        search_payload = await _post_json(
            SEARCH_API_URL,
            "lavka_selfcheck.search",
            {
                "text": _settings.selfcheck_query,
                "productsLimit": 10,
                "subcategoriesLimit": 0,
                "position": {"location": [_settings.lon, _settings.lat]},
                "isSupermarket": False,
            },
        )
    except Exception as exc:
        checks["search"] = R.selfcheck_error_entry(exc, baseline=search_baseline)
    else:
        try:
            items, search_warnings, is_empty = parser.parse_search_response(search_payload, limit=10)
        except ValueError as exc:
            checks["search"] = R.selfcheck_entry(
                "drift", baseline=search_baseline, reason="parse_smoke_failed", notes=[str(exc)]
            )
        else:
            if is_empty or not items:
                checks["search"] = R.selfcheck_entry(
                    "drift",
                    baseline=search_baseline,
                    reason="empty_search",
                    notes=[f"evergreen query {_settings.selfcheck_query!r} yielded 0 items"],
                )
            else:
                priced = [it for it in items if it.price_rub is not None]
                priced_canaries = [it for it in priced if it.slug or it.product_id]
                canary = priced_canaries[0] if priced_canaries else items[0]
                live_slug = canary.slug or canary.product_id
                live_sig = R.shape_signature(search_payload)
                drift = R.diff_keys(SEARCH_SHAPE_REFERENCE, live_sig)
                search_health_warns = R.health_warnings(search_warnings)
                if drift_warn := R.shape_drift_warning(search_payload, SEARCH_REQUIRED_KEYS, source="lavka_search"):
                    checks["search"] = R.selfcheck_entry(
                        "drift",
                        baseline=search_baseline,
                        reason="shape_drift",
                        notes=[drift_warn],
                        shape_missing=drift["missing"],
                        shape_added=drift["added"],
                    )
                elif reason := R.price_gate(len(items), len(priced)):
                    checks["search"] = R.selfcheck_entry(
                        "drift",
                        baseline=search_baseline,
                        reason=reason,
                        priced=0,
                        notes=["no item carried a readable everyday price"],
                    )
                elif search_health_warns:
                    checks["search"] = R.selfcheck_entry(
                        "drift",
                        baseline=search_baseline,
                        reason="parse_smoke_failed",
                        priced=len(priced),
                        notes=search_health_warns[:5],
                    )
                else:
                    checks["search"] = R.selfcheck_entry(
                        "healthy",
                        baseline=search_baseline,
                        priced=len(priced),
                        notes=[f"{len(items)} items parsed, {len(priced)} priced"],
                        shape_added=drift["added"],
                    )

    checks["card"] = await _selfcheck_probe_card(live_slug, card_baseline)
    result_dict = R.selfcheck_result(
        "lavka",
        checks,
        required=("search", "card"),
        server_version=SERVER_VERSION,
        server_started_at=SERVER_STARTED_AT,
        process_id=None,
    )
    log_event("lavka_selfcheck.done", status=result_dict.get("status"))
    return LavkaSelfcheckResponse(**result_dict, cache_stats=_cache.stats.as_dict())


# END_BLOCK_SELFCHECK

apply_compact_output_schemas(mcp)
register_reference_resources(mcp)
