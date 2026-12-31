"""Magnit (magnit.ru) MCP connector.

Magnit exposes its webgate v2 JSON catalog API anonymously over plain HTTPS
(Tier 1 — no credentials, no cookies required, no browser). Verified live
2026-12-04 on ``https://magnit.ru/``:
  - ``POST /webgate/v2/goods/search`` — genuine text search with pagination,
    prices in kopecks, loyalty-card badges («По карте»), weighted shelf steps,
    and ratings.
  - ``GET /webgate/v2/goods/{id}/stores/{storeCode}?storetype=1&catalogtype=1``
    — single product card with nutrition facts, composition, brand, and specs.
    (Note: lowercase ``storetype`` / ``catalogtype`` query params are required;
    unknown SKUs answer HTTP 422 ``goods_not_found``.)

Grocery data-truth invariants:
  - Regular single-unit/step ``price_rub`` NEVER mixes conditional «По карте»
    (Карта Магнит Плюс) loyalty-card prices: items carrying the «По карте» badge
    populate ``card_price_rub`` with ``price_kind="loyalty_card"`` and leave
    ``price_rub=None``.
  - Missing, zero, or out-of-stock prices are ``None`` — never ``0``.
  - Weighted produce exposes explicit ``unit`` (shelf step, e.g. ``"800г"``),
    ``weight_g``, ``unit_price_rub`` (everyday base-unit rate),
    ``card_unit_price_rub`` (conditional «По карте» base-unit rate), and
    ``unit_price_label`` (e.g. ``"1кг"``).
  - Only parser-validated, healthy responses enter the in-process TTL cache
    (``R-CACHE-VALIDATED``).

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC. Use
``log_event`` (stderr).
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose read-only Magnit grocery search, product cards, and CLI selfcheck over anonymous HTTPS webgate v2.
# SCOPE: Paced bounded GET/POST JSON reads, strict ID/store-code validation, loyalty/weight truth, validated caching.
# DEPENDS: FastMCP; httpx; mcp_core grocery_location/transport/cache/errors/logging/output_schema/redact/resilience/resources; parser; models_output; settings; shape_reference.
# LINKS: M-MAGNIT; M-MAGNIT-PARSER; M-HTTP-TIER; R-NO-FABRICATION; R-INPUT-TRUST; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; R-STDOUT; R-GROCERY-LOCATION.evidence.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _search_warnings: Validate the quoted points against the requested store before returning or caching results.
# _send_request: Paced, bounded, retry-aware HTTPS GET/POST returning (status, body) without retrying 429.
# _classify_response: Map HTTP errors, 422 goods_not_found, and ServicePipe challenge walls to typed ToolErrors.
# _validate_search_items: Run structural offer validation and count loyalty-only vs unpriced items honestly.
# _fetch_search_json: Fetch and validate webgate v2 search JSON with R-CACHE-VALIDATED admission.
# _fetch_card_json: Fetch and validate webgate v2 card JSON with R-CACHE-VALIDATED admission.
# magnit_search: Search Magnit grocery catalog with pagination, store_code override, and loyalty separation.
# magnit_card: Fetch one Magnit product card by validated numeric ID or magnit.ru URL.
# magnit_selfcheck: CLI-only uncached tri-state drift canary chaining search into card.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
from contextvars import ContextVar
from typing import Annotated, Any

import httpx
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
from mcp_core.grocery_location import store_quote_warnings
from mcp_core.http import parse_retry_after
from mcp_core.logging import log_event
from mcp_core.output_schema import apply_compact_output_schemas
from mcp_core.pacing import host_cooldowns
from mcp_core.redact import redact_error_text as _redact
from mcp_core.resources import register_reference_resources
from mcp_core.transport import (
    DEFAULT_USER_AGENT,
    RETRYABLE_STATUSES,
    BodyTooLargeError,
    RateLimiter,
    build_client,
    proxy_from_env,
    read_capped_text,
)
from pydantic import Field

from magnit_connector import parser
from magnit_connector.models_output import (
    MagnitCardResponse,
    MagnitProduct,
    MagnitSearchResponse,
    MagnitSelfcheckEntry,
    MagnitSelfcheckResponse,
    MetaOut,
)
from magnit_connector.settings import get_settings
from magnit_connector.shape_reference import CARD_REQUIRED_KEYS, SEARCH_REQUIRED_KEYS

_settings = get_settings()

SERVER_VERSION = "3.1.2"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

SITE_BASE = parser.SITE_BASE
ALLOWED_HOSTS = parser.ALLOWED_HOSTS
SEARCH_ENDPOINT = f"{SITE_BASE}/webgate/v2/goods/search"
_DEFAULT_429_COOLDOWN_S = 30.0

HEADERS = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ru-RU,ru;q=0.9",
    "Content-Type": "application/json",
    "Origin": SITE_BASE,
    "Referer": f"{SITE_BASE}/",
}

mcp = FastMCP(
    name="magnit-connector",
    version=SERVER_VERSION,
    instructions=(
        "Magnit (magnit.ru) Russian grocery chain: text search and product cards via public "
        "webgate v2 JSON API over anonymous HTTPS. Regular everyday price_rub never mixes "
        "conditional 'По карте' (Карта Магнит Плюс) prices, which stay in card_price_rub. "
        "Every tool's full field list and error codes are MCP resources (`guide://<source>/<tool>`); "
        "all error codes together are `marketplace://errors`."
    ),
)

_limiter = RateLimiter(min_gap_s=_settings.min_gap)
_cache: TTLCache[dict[str, Any]] = TTLCache(ttl_s=_settings.cache_ttl, max_entries=128)
_BYPASS_CACHE: ContextVar[bool] = ContextVar("_magnit_bypass_cache", default=False)


def _proxy() -> str | None:
    return (_settings.proxy.get_secret_value() or "").strip() or proxy_from_env("MAGNIT_PROXY")


# START_BLOCK_HTTP_FETCH


async def _send_request(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    json_body: dict[str, Any] | None = None,
) -> tuple[int, str]:
    """Execute one paced, bounded HTTPS GET/POST without retrying 429 or other 4xx."""
    cooldowns = host_cooldowns()
    active = cooldowns.active("magnit.ru")
    if active is not None:
        raise_tool_error(RateLimitedError("magnit", retry_after_s=active.remaining_s))

    attempt = 0
    last_exc: Exception | None = None
    last_result: tuple[int, str] | None = None
    while attempt <= _settings.net_retries:
        await _limiter.wait()
        try:
            request = client.build_request(method, url, headers=HEADERS, json=json_body)
            response = await client.send(request, stream=True)
            try:
                if response.status_code == 429:
                    retry_s = parse_retry_after(response.headers.get("retry-after"))
                    cooldown_s = retry_s if (retry_s and retry_s > 0) else _DEFAULT_429_COOLDOWN_S
                    cooldowns.record("magnit.ru", cooldown_s, reason="rate_limited", status_code=429)
                elif 200 <= response.status_code < 300:
                    cooldowns.clear("magnit.ru")
                limit = (
                    min(_settings.max_body_bytes, 64_000) if response.status_code >= 400 else _settings.max_body_bytes
                )
                text = await read_capped_text(response, limit)
                result = (response.status_code, text)
            finally:
                await response.aclose()
            if response.status_code in RETRYABLE_STATUSES and attempt < _settings.net_retries:
                last_result = result
                await asyncio.sleep(_settings.net_backoff_s * (2**attempt))
                attempt += 1
                continue
            return result
        except httpx.TransportError as exc:
            last_exc = exc
            if attempt == _settings.net_retries:
                break
            await asyncio.sleep(_settings.net_backoff_s * (2**attempt))
            attempt += 1
    if last_result is not None:
        return last_result
    raise last_exc if last_exc else RuntimeError("request failed without an exception")


def _classify_response(status: int, text: str, label: str) -> dict[str, Any]:
    """Classify HTTP status, challenge shells, and JSON decode into a dict or typed ToolError."""
    if status == 429:
        active = host_cooldowns().active("magnit.ru")
        raise_tool_error(RateLimitedError("magnit", retry_after_s=active.remaining_s if active else None))
    if status == 404:
        raise_tool_error(NotFoundError(f"{label}: resource not found", provider="magnit"))
    if status == 422:
        try:
            err_obj = json.loads(text)
        except json.JSONDecodeError:
            err_obj = None
        if isinstance(err_obj, dict) and err_obj.get("code") == "goods_not_found":
            raise_tool_error(NotFoundError(f"{label}: product not found at this store", provider="magnit"))
        raise_tool_error(TransportDownError(f"{label}: upstream HTTP 422", provider="magnit", status_code=422))
    if parser.looks_like_challenge(text):
        raise_tool_error(
            ChallengeRequiredError(
                f"{label}: magnit.ru returned an anti-bot challenge page (HTTP {status})",
                provider="magnit",
                challenge_type="servicepipe",
                user_action=(
                    "Magnit returned an anti-bot challenge page to anonymous HTTP; wait before retrying "
                    "or configure MAGNIT_PROXY with a residential network."
                ),
            )
        )
    if status >= 500:
        raise_tool_error(TransportDownError(f"{label}: upstream HTTP {status}", provider="magnit", status_code=status))
    if status != 200:
        raise_tool_error(
            TransportDownError(f"{label}: unexpected HTTP {status}", provider="magnit", status_code=status)
        )
    if not text.strip():
        raise_tool_error(TransportDownError(f"{label}: empty response body", provider="magnit"))
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise_tool_error(ParserDriftError(f"{label}: response is not valid JSON ({exc.msg})", provider="magnit"))
    if not isinstance(data, dict):
        raise_tool_error(ParserDriftError(f"{label}: expected JSON object at top level", provider="magnit"))
    return data


async def _request_json(
    method: str,
    url: str,
    label: str,
    *,
    json_body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run one anonymous HTTPS request, catching TimeoutException before TransportError."""
    log_event(f"{label}.fetch", level=logging.DEBUG, logger_name=__name__, method=method, url=url)
    client = build_client(timeout_s=_settings.timeout, headers=HEADERS, proxy=_proxy())
    async with client:
        try:
            status, text = await _send_request(client, method, url, json_body=json_body)
        except ToolError:
            raise
        except httpx.TimeoutException as exc:
            detail = _redact(str(exc)).strip() or "(no message)"
            raise_tool_error(UpstreamTimeoutError(f"{label}: {type(exc).__name__}: {detail}", provider="magnit"))
            raise AssertionError("unreachable") from exc  # pragma: no cover
        except (httpx.TransportError, BodyTooLargeError) as exc:
            detail = _redact(str(exc)).strip() or "(no message)"
            raise_tool_error(TransportDownError(f"{label}: {type(exc).__name__}: {detail}", provider="magnit"))
            raise AssertionError("unreachable") from exc  # pragma: no cover
    return _classify_response(status, text, label)


# END_BLOCK_HTTP_FETCH
# START_BLOCK_VALIDATION_AND_CACHE


def _effective_validation_row(row: dict[str, Any]) -> dict[str, Any]:
    """Project a loyalty-only row's conditional price for structural drift checks without mutating public fields."""
    effective = row.get("price_rub") if row.get("price_rub") is not None else row.get("card_price_rub")
    return {
        "title": row.get("title"),
        "price_rub": effective,
        "in_stock": row.get("in_stock"),
        "rating": row.get("rating"),
        "rating_count": row.get("rating_count"),
    }


def _validate_search_items(rows: list[dict[str, Any]]) -> list[str]:
    """Validate search rows against R-NO-FABRICATION and add informational stock/loyalty notes."""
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
    else:
        warnings.append(
            f"info:all_out_of_stock: all {len(rows)} returned items are out of stock at this Magnit store (prices=None)"
        )
    loyalty_only = sum(1 for row in rows if row.get("price_rub") is None and row.get("card_price_rub") is not None)
    if loyalty_only:
        warnings.append(
            f"info:loyalty_card_prices: {loyalty_only}/{len(rows)} items quote only a conditional "
            "'По карте' (Карта Магнит Плюс) price (price_rub=None; see card_price_rub)"
        )
    return warnings


def _search_warnings(rows: list[dict[str, Any]], store_code: str) -> list[str]:
    warnings = store_quote_warnings("magnit", store_code, (row.get("quoted_store_code") for row in rows))
    return [*warnings, *_validate_search_items(rows)]


def _cacheable_search(data: dict[str, Any], *, store_code: str) -> bool:
    """R-CACHE-VALIDATED: admit only structurally valid, healthy search payloads."""
    try:
        if any(key not in data for key in SEARCH_REQUIRED_KEYS):
            return False
        parsed = parser.parse_search(data, store_code=store_code)
        rows = parsed["items"]
        if not rows:
            return parsed["total"] == 0
        warnings = _search_warnings(rows, store_code)
        return not R.health_warnings(warnings)
    except Exception:
        return False


def _cacheable_card(data: dict[str, Any], *, product_id: str, store_code: str) -> bool:
    """R-CACHE-VALIDATED: admit only structurally valid, healthy product cards."""
    try:
        if any(key not in data for key in CARD_REQUIRED_KEYS):
            return False
        card, warnings = parser.parse_card(data, product_id=product_id, store_code=store_code)
        if not card.get("title"):
            return False
        if card.get("in_stock") is not False and card.get("price_rub") is None and card.get("card_price_rub") is None:
            return False
        val_warnings = R.validate_offer(_effective_validation_row(card), require_title=True)
        return not R.health_warnings(warnings + val_warnings)
    except Exception:
        return False


async def _fetch_search_json(query: str, *, offset: int, limit: int, store_code: str) -> dict[str, Any]:
    body = {
        "term": query,
        "pagination": {"limit": limit, "offset": offset},
        "sort": {"order": "desc", "type": "popularity"},
        "storeCode": store_code,
        "storeType": _settings.store_type,
        "catalogType": _settings.catalog_type,
        "includeAdultGoods": True,
    }
    cache_key = f"search:{store_code}:{query.lower()}:o{offset}:l{limit}"

    async def fetch() -> dict[str, Any]:
        return await _request_json("POST", SEARCH_ENDPOINT, "magnit_search", json_body=body)

    if _BYPASS_CACHE.get():
        return await fetch()
    return await _cache.get_or_fetch(
        cache_key,
        fetch,
        cache_if=lambda data: _cacheable_search(data, store_code=store_code),
    )


async def _fetch_card_json(product_id: str, *, store_code: str) -> dict[str, Any]:
    url = (
        f"{SITE_BASE}/webgate/v2/goods/{product_id}/stores/{store_code}"
        f"?storetype={_settings.store_type}&catalogtype={_settings.catalog_type}"
    )
    cache_key = f"card:{store_code}:{product_id}"

    async def fetch() -> dict[str, Any]:
        return await _request_json("GET", url, "magnit_card")

    if _BYPASS_CACHE.get():
        return await fetch()
    return await _cache.get_or_fetch(
        cache_key,
        fetch,
        cache_if=lambda data: _cacheable_card(data, product_id=product_id, store_code=store_code),
    )


def _resolve_store_code(store_code: str | None) -> str:
    raw = _settings.store_code if store_code is None else store_code
    valid = parser.validate_store_code(raw)
    if not valid:
        raise_tool_error(BadRequestError(f"invalid store_code {raw!r}: expected 3..10 positive numeric digits"))
    return valid


# END_BLOCK_VALIDATION_AND_CACHE
# START_BLOCK_TOOLS


@mcp.tool(
    name="magnit_search",
    annotations=ToolAnnotations(
        title="Magnit Grocery Search",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def magnit_search(
    query: Annotated[
        str,
        Field(
            min_length=2,
            max_length=200,
            description="Grocery search query in Russian or Latin (e.g. 'молоко 3.2%', 'кофе молотый', 'яблоки').",
        ),
    ],
    offset: Annotated[int, Field(default=0, ge=0, le=1000, description="0-based item offset for pagination.")] = 0,
    limit: Annotated[int, Field(default=20, ge=1, le=50, description="Maximum items to return (1..50).")] = 20,
    store_code: Annotated[
        str | None,
        Field(
            default=None,
            description="Optional numeric Magnit store code (defaults to MAGNIT_STORE_CODE, 992301).",
        ),
    ] = None,
    ctx: Context | None = None,
) -> MagnitSearchResponse:
    """Search Magnit (magnit.ru) grocery catalog via public webgate v2 JSON API.

    Strictly separates regular everyday prices (`price_rub`) from conditional
    «По карте» (Карта Магнит Плюс) prices (`card_price_rub`): when Magnit marks
    an item with «По карте», `price_rub` is None and the card price stays in
    `card_price_rub`. Weighted items expose their shelf step in `unit`/`weight_g`
    and base-unit rates in `unit_price_rub` (regular) / `card_unit_price_rub`
    («По карте») with `unit_price_label`.

    Missing, zero, or out-of-stock prices are always None — never 0. Zero
    matches return an empty healthy list with `info:no_results`.

    Full field list and error codes: `guide://magnit/magnit_search`.
    """
    text = (query or "").strip()
    if len(text) < 2:
        raise_tool_error(BadRequestError("query must be at least 2 characters"))
    resolved_store = _resolve_store_code(store_code)

    log_event("magnit_search.start", query=text, offset=offset, limit=limit, store_code=resolved_store)
    try:
        data = await _fetch_search_json(text, offset=offset, limit=limit, store_code=resolved_store)
        if any(key not in data for key in SEARCH_REQUIRED_KEYS):
            raise_tool_error(
                ParserDriftError(
                    "magnit_search: webgate v2 payload missing required keys (items/pagination)",
                    provider="magnit",
                )
            )
        try:
            parsed = parser.parse_search(data, store_code=resolved_store)
        except ValueError as exc:
            raise_tool_error(ParserDriftError(f"magnit_search: {exc}", provider="magnit"))

        raw_rows: list[dict[str, Any]] = list(parsed["items"])[:limit]
        warnings: list[str] = []
        if not raw_rows:
            warnings.append(f"info:no_results: Magnit found no products for {text!r} at store {resolved_store}")
        else:
            if all(not (row.get("title") or row.get("price_rub") or row.get("card_price_rub")) for row in raw_rows):
                raise_tool_error(
                    ParserDriftError(
                        f"magnit_search: {len(raw_rows)} items arrived without titles or prices — API shape drifted",
                        provider="magnit",
                    )
                )
            warnings.extend(_search_warnings(raw_rows, resolved_store))

        items = [MagnitProduct.model_validate(row) for row in raw_rows]
        healthy = not R.health_warnings(warnings)
        log_event("magnit_search.done", query=text, returned=len(items), total=parsed["total"])
        return MagnitSearchResponse(
            query=text,
            corrected_term=parsed["corrected_term"],
            store_code=resolved_store,
            offset=offset,
            limit=limit,
            total_available=parsed["total"],
            has_more=parsed["has_more"],
            next_offset=parsed["next_offset"],
            returned=len(items),
            items=items,
            meta=MetaOut(
                source="magnit_search",
                healthy=healthy,
                warnings=R.bound_warnings(warnings),
                extraction="webgate_v2_search",
            ),
        )
    except ToolError:
        raise
    except Exception as exc:
        log_event("magnit_search.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"magnit_search failed: {exc}"), provider="magnit")


@mcp.tool(
    name="magnit_card",
    annotations=ToolAnnotations(
        title="Magnit Product Card",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def magnit_card(
    product_id_or_url: Annotated[
        str,
        Field(
            min_length=1,
            max_length=300,
            description=(
                "Numeric Magnit goods ID (e.g. '8000008410') or full product URL on "
                "https://magnit.ru/product/<id>-<slug> — take it from magnit_search."
            ),
        ),
    ],
    store_code: Annotated[
        str | None,
        Field(
            default=None,
            description="Optional numeric Magnit store code (defaults to MAGNIT_STORE_CODE, 992301).",
        ),
    ] = None,
    ctx: Context | None = None,
) -> MagnitCardResponse:
    """Fetch full product details from Magnit: prices, weight/unit, nutrition, composition, stock.

    Input is strictly host- and shape-validated before any network request.
    Regular everyday `price_rub` stays separate from conditional «По карте»
    `card_price_rub`; missing, zero, or out-of-stock prices are None — never 0.

    Full field list and error codes: `guide://magnit/magnit_card`.
    """
    pid = parser.extract_product_id(product_id_or_url)
    if not pid:
        raise_tool_error(
            BadRequestError(
                f"invalid product_id_or_url {product_id_or_url!r}: expected numeric Magnit product ID or https://magnit.ru/product/<id> URL"
            )
        )
    resolved_store = _resolve_store_code(store_code)

    log_event("magnit_card.start", product_id=pid, store_code=resolved_store)
    try:
        data = await _fetch_card_json(pid, store_code=resolved_store)
        if any(key not in data for key in CARD_REQUIRED_KEYS):
            raise_tool_error(
                ParserDriftError(
                    f"magnit_card: webgate v2 card payload missing required keys for id={pid}",
                    provider="magnit",
                )
            )
        try:
            card, warnings = parser.parse_card(data, product_id=pid, store_code=resolved_store)
        except ValueError as exc:
            raise_tool_error(ParserDriftError(f"magnit_card: {exc}", provider="magnit"))

        warnings.extend(R.validate_offer(_effective_validation_row(card), require_title=True))
        healthy = not R.health_warnings(warnings)
        log_event(
            "magnit_card.done", product_id=pid, price=card.get("price_rub"), card_price=card.get("card_price_rub")
        )
        return MagnitCardResponse.model_validate(
            {
                **card,
                "meta": MetaOut(
                    source="magnit_card",
                    healthy=healthy,
                    warnings=R.bound_warnings(warnings),
                    extraction="webgate_v2_card",
                ),
            }
        )
    except ToolError:
        raise
    except Exception as exc:
        log_event("magnit_card.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"magnit_card failed: {exc}"), provider="magnit")


# END_BLOCK_TOOLS
# START_BLOCK_SELFCHECK


# CLI-only drift canary: ``marketplace-mcp doctor`` imports and calls magnit_selfcheck()
# directly. Deliberately NOT registered as an MCP tool.
async def magnit_selfcheck(ctx: Context | None = None) -> MagnitSelfcheckResponse:
    """Probe Magnit search and card webgate v2 APIs uncached and return a tri-state verdict."""
    log_event("magnit_selfcheck.start")
    checks: dict[str, MagnitSelfcheckEntry] = {}
    probe_id: str | None = None

    token = _BYPASS_CACHE.set(True)
    try:
        try:
            search = await magnit_search(query=_settings.selfcheck_query, offset=0, limit=5, ctx=None)
            priced = [item for item in search.items if item.price_rub is not None or item.card_price_rub is not None]
            reason = R.price_gate(len(search.items), len(priced))
            if reason is None and not search.items:
                reason = "empty_search"
            elif reason is None and not search.meta.healthy:
                reason = "unhealthy"
            healthy = bool(search.items) and bool(priced) and search.meta.healthy
            notes = [] if healthy else (list(search.meta.warnings) or ["search parsed but produced no priced items"])
            checks["search"] = MagnitSelfcheckEntry.model_validate(
                {
                    "state": "healthy" if healthy else "drift",
                    "detail": (
                        f"extraction={search.meta.extraction} returned={search.returned} "
                        f"total={search.total_available} priced={len(priced)}"
                    ),
                    "notes": notes,
                    "reason": reason,
                    "priced": len(priced),
                }
            )
            # Prefer an item carrying a regular everyday price for the chained card check.
            for item in search.items:
                if item.product_id and item.price_rub is not None:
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
            checks["search"] = MagnitSelfcheckEntry.model_validate(err_entry)

        if probe_id:
            try:
                card = await magnit_card(product_id_or_url=probe_id, ctx=None)
                has_price = card.price_rub is not None or card.card_price_rub is not None
                healthy = bool(card.title) and has_price and card.meta.healthy
                notes = [] if healthy else (list(card.meta.warnings) or ["card parsed without title or usable price"])
                checks["card"] = MagnitSelfcheckEntry.model_validate(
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
                                "no_prices" if not has_price else ("title_missing" if not card.title else "unhealthy")
                            )
                        ),
                    }
                )
            except Exception as exc:
                err_entry = R.selfcheck_error_entry(exc, baseline=probe_id)
                err_entry["detail"] = _redact(str(exc))[:200]
                checks["card"] = MagnitSelfcheckEntry.model_validate(err_entry)
        else:
            checks["card"] = MagnitSelfcheckEntry.model_validate(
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

    log_event("magnit_selfcheck.done", status=status, checks=len(checks))
    return MagnitSelfcheckResponse(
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
