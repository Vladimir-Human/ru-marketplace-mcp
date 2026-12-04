"""Auchan (auchan.ru) MCP connector.

Auchan is a major Russian grocery hypermarket chain whose public ``/v1/`` JSON
API answers anonymously over plain HTTPS — no credentials, no TLS impersonation,
no Chrome. (HTML storefront pages on ``www.auchan.ru`` sit behind Qrator JS
401, while the ``/v1/`` JSON routes answer HTTP 200 directly.) Verified live
2026-12-03 on ``https://www.auchan.ru/v1/``.

Endpoints used:
  - ``POST /v1/search?merchantId=<id>&page=1&perPage=60`` with ``{"query": ...}``
    — full-catalog text search (returns the Diginetica match batch in one shot;
    no multi-page cursor).
  - ``GET /v1/catalog/product-detail?code=<slug>&merchantId=<id>`` — full card
    with regular/loyalty/deli prices, nutrition, characteristics, EAN, and
    store availability.

Data-truth invariants:
  - ``price_rub`` is always the everyday non-card price for ``per_item`` /
    ``per_kg`` goods, or ``None`` when absent/zero/out-of-stock/per-100g.
  - Conditional «Карта АШАН» prices (``discount.is_pl_discount=true``) stay in
    ``card_price_rub`` (or ``card_price_per_100g_rub``), never ``price_rub``.
  - Per-100g weighed deli quotes (``price.per="weight_100g"``) never populate
    ``price_rub``; see ``price_per_100g_rub`` and per-kg ``unit_price_rub``.
  - Only validated healthy payloads enter ``_cache`` (R-CACHE-VALIDATED).

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC. Use
``log_event`` (stderr).
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose read-only Auchan grocery search, product cards, and CLI selfcheck over anonymous HTTPS.
# SCOPE: Paced bounded HTTP JSON reads, strict slug/host validation, validated caching, tri-state selfcheck.
# DEPENDS: FastMCP; httpx; mcp_core transport/cache/errors/http/logging/output_schema/pacing/redact/resilience/resources; parser; models_output; settings.
# LINKS: M-AUCHAN; M-AUCHAN-PARSER; M-HTTP-TIER; R-NO-FABRICATION; R-INPUT-TRUST; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; R-NO-MCP-LOGGING; R-STDOUT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _request_raw: Bounded retried GET/POST helper for www.auchan.ru /v1/ JSON endpoints (no retry on 429/4xx).
# _decode_json: Classify HTTP status, WAF walls, and JSON syntax into typed ToolErrors.
# _search_warnings: Build offer-validation and deli/card-only notes for a search batch.
# _card_warnings: Build offer-validation and deli/card-only notes for a product card.
# auchan_search: Search Auchan grocery catalog by text query and optional merchant_id.
# auchan_card: Fetch one Auchan product card by validated slug or www.auchan.ru product URL.
# auchan_selfcheck: CLI-only tri-state drift canary chaining search into card.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
import urllib.parse
from contextvars import ContextVar
from typing import Annotated, Any

import httpx
from fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations
from mcp_core import resilience as R
from mcp_core.cache import TTLCache
from mcp_core.errors import (
    BadRequestError,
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
from mcp_core.logging import log_event
from mcp_core.output_schema import apply_compact_output_schemas
from mcp_core.pacing import host_cooldowns, normalize_host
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

from auchan_connector import parser
from auchan_connector.models_output import (
    AuchanCardResponse,
    AuchanProductOut,
    AuchanSearchResponse,
    AuchanSelfcheckEntry,
    AuchanSelfcheckResponse,
    MetaOut,
)
from auchan_connector.settings import get_settings

_settings = get_settings()

SERVER_VERSION = "2.12.0"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

SITE_BASE = parser.SITE_BASE
API_HOST = "www.auchan.ru"
DEFAULT_429_COOLDOWN_S = 30.0
SEARCH_API_URL = f"{SITE_BASE}/v1/search"
DETAIL_API_URL = f"{SITE_BASE}/v1/catalog/product-detail"

HEADERS = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
    "Origin": SITE_BASE,
    "Referer": f"{SITE_BASE}/",
}

mcp = FastMCP(
    name="auchan-connector",
    version=SERVER_VERSION,
    instructions=(
        "Every tool's full field list and error codes are MCP resources (`guide://<source>/<tool>`); "
        "all error codes together are `marketplace://errors`."
    ),
)

_limiter = RateLimiter(min_gap_s=_settings.min_gap)
_cache: TTLCache[Any] = TTLCache(ttl_s=_settings.cache_ttl, max_entries=128)
_BYPASS_CACHE: ContextVar[bool] = ContextVar("_auchan_bypass_cache", default=False)


def _proxy() -> str | None:
    return (_settings.proxy.get_secret_value() or "").strip() or proxy_from_env("AUCHAN_PROXY")


def _resolve_merchant_id(merchant_id: int | None) -> int:
    if merchant_id is None:
        return _settings.merchant_id
    if isinstance(merchant_id, bool) or not isinstance(merchant_id, int) or not (1 <= merchant_id <= 99999):
        raise_tool_error(BadRequestError(f"invalid merchant_id {merchant_id!r}: expected integer 1..99999"))
    return merchant_id


# START_BLOCK_HTTP_FETCH


def _note_cooldown(host: str, status_code: int, headers: Any) -> None:
    cooldowns = host_cooldowns()
    if status_code == 429:
        raw_retry_after = headers.get("retry-after") if headers is not None and hasattr(headers, "get") else None
        delay = parse_retry_after(raw_retry_after if isinstance(raw_retry_after, str) else None)
        cooldown_s = delay if (delay is not None and delay > 0) else DEFAULT_429_COOLDOWN_S
        cooldowns.record(host, cooldown_s, reason="rate_limited", status_code=429)
    elif 200 <= status_code < 300:
        cooldowns.clear(host)


async def _request_raw(
    method: str,
    url: str,
    *,
    json_body: dict[str, Any] | None = None,
) -> tuple[int, str]:
    """Bounded retried GET/POST on www.auchan.ru without following redirects or retrying 4xx/429."""
    host = normalize_host(urllib.parse.urlsplit(url).hostname or "") or API_HOST
    active = host_cooldowns().active(host)
    if active is not None:
        raise_tool_error(RateLimitedError("auchan", retry_after_s=round(active.remaining_s, 1)))
    attempt = 0
    last_exc: Exception | None = None
    last_result: tuple[int, str] | None = None
    client = build_client(timeout_s=_settings.timeout, headers=HEADERS, proxy=_proxy())
    async with client:
        while attempt <= _settings.net_retries:
            await _limiter.wait()
            try:
                request = client.build_request(method, url, json=json_body)
                response = await client.send(request, stream=True)
                try:
                    _note_cooldown(host, response.status_code, response.headers)
                    limit = (
                        min(_settings.max_body_bytes, 64_000)
                        if response.status_code >= 400
                        else _settings.max_body_bytes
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
            except httpx.TimeoutException as exc:
                last_exc = exc
                if attempt == _settings.net_retries:
                    break
                await asyncio.sleep(_settings.net_backoff_s * (2**attempt))
                attempt += 1
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt == _settings.net_retries:
                    break
                await asyncio.sleep(_settings.net_backoff_s * (2**attempt))
                attempt += 1
    if last_result is not None:
        return last_result
    raise last_exc if last_exc else RuntimeError("request failed without an exception")


def _decode_json(status: int, text: str, label: str) -> Any:
    """Classify HTTP status, Qrator/WAF walls, and JSON syntax into typed ConnectorErrors."""
    if status == 429:
        active = host_cooldowns().active(API_HOST)
        retry_after_s = round(active.remaining_s, 1) if active is not None else None
        raise_tool_error(RateLimitedError("auchan", retry_after_s=retry_after_s))
    if status == 404:
        raise_tool_error(NotFoundError(f"{label}: resource not found", provider="auchan"))
    if status in (401, 403):
        wall = " (Qrator/WAF block)" if parser.looks_like_waf(text) else ""
        raise_tool_error(
            TransportDownError(f"{label}: upstream refused HTTP {status}{wall}", provider="auchan", status_code=status)
        )
    if status >= 500:
        raise_tool_error(TransportDownError(f"{label}: upstream HTTP {status}", provider="auchan", status_code=status))
    if status != 200:
        raise_tool_error(
            TransportDownError(f"{label}: unexpected HTTP {status}", provider="auchan", status_code=status)
        )
    if not text.strip():
        raise_tool_error(TransportDownError(f"{label}: empty response body", provider="auchan"))
    if parser.looks_like_waf(text):
        raise_tool_error(
            TransportDownError(f"{label}: Qrator/WAF HTML wall returned instead of JSON", provider="auchan")
        )
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise_tool_error(ParserDriftError(f"{label}: invalid JSON payload ({exc.msg})", provider="auchan"))


async def _fetch_json(
    method: str,
    url: str,
    label: str,
    *,
    cache_key: str,
    validator: Any,
    json_body: dict[str, Any] | None = None,
) -> Any:
    """Fetch and validate JSON with R-CACHE-VALIDATED caching and explicit timeout classification."""

    async def fetch() -> Any:
        log_event(f"{label}.fetch", level=logging.DEBUG, logger_name=__name__, url=url)
        try:
            status, text = await _request_raw(method, url, json_body=json_body)
        except httpx.TimeoutException as exc:
            detail = _redact(str(exc)).strip() or "(no message)"
            raise_tool_error(UpstreamTimeoutError(f"{label}: {type(exc).__name__}: {detail}", provider="auchan"))
            raise AssertionError("unreachable") from exc  # pragma: no cover
        except (httpx.TransportError, BodyTooLargeError) as exc:
            detail = _redact(str(exc)).strip() or "(no message)"
            raise_tool_error(TransportDownError(f"{label}: {type(exc).__name__}: {detail}", provider="auchan"))
            raise AssertionError("unreachable") from exc  # pragma: no cover
        return _decode_json(status, text, label)

    if _BYPASS_CACHE.get():
        return await fetch()
    return await _cache.get_or_fetch(cache_key, fetch, cache_if=validator)


# END_BLOCK_HTTP_FETCH
# START_BLOCK_VALIDATION


def _validation_row(item: dict[str, Any]) -> dict[str, Any]:
    """Build a validation view where genuine per-100g deli and card-only quotes don't trip instock_no_price."""
    row = dict(item)
    if row.get("price_rub") is None:
        if row.get("price_unit") == "per_100g":
            deli_price = row.get("price_per_100g_rub")
            if deli_price is None:
                deli_price = row.get("card_price_per_100g_rub")
            if deli_price is not None:
                row["price_rub"] = deli_price
        elif row.get("card_price_rub") is not None:
            row["price_rub"] = row["card_price_rub"]
    return row


def _search_warnings(items: list[AuchanProductOut]) -> list[str]:
    if not items:
        return []
    rows = [_validation_row(item.model_dump()) for item in items]
    active_rows = [row for row in rows if row.get("in_stock") is not False]
    warnings = R.validate_items(rows, require_title=True, absent_price=None)
    if active_rows:
        if all(R.coerce_price(row.get("price_rub")) is None for row in active_rows):
            warnings.append("no_prices_on_page")
    else:
        warnings.append(f"info:all_out_of_stock: all {len(items)} matching items are unavailable at this store")
    per_100g = sum(1 for it in items if it.price_unit == "per_100g" and it.price_per_100g_rub is not None)
    if per_100g:
        warnings.append(
            f"info:per_100g_pricing: {per_100g}/{len(items)} items are weighed deli items quoted per 100g "
            "(price_rub is null; see price_per_100g_rub and per-kg unit_price_rub)"
        )
    card_only = sum(
        1
        for it in items
        if it.price_rub is None
        and it.price_per_100g_rub is None
        and (it.card_price_rub is not None or it.card_price_per_100g_rub is not None)
    )
    if card_only:
        warnings.append(
            f"info:card_only_price: {card_only}/{len(items)} items expose only a «Карта АШАН» loyalty price without a regular price"
        )
    return warnings


def _card_warnings(parsed: dict[str, Any]) -> list[str]:
    warnings: list[str] = []
    if parsed.get("price_unit") == "per_100g" and parsed.get("price_per_100g_rub") is not None:
        warnings.append(
            "info:per_100g_pricing: weighed deli item quoted per 100g (price_rub is null; see price_per_100g_rub and unit_price_rub)"
        )
    elif parsed.get("price_rub") is None:
        if parsed.get("in_stock") is False:
            warnings.append("info:out_of_stock_no_price: item is unavailable or out of stock at this store")
        elif parsed.get("card_price_rub") is not None or parsed.get("card_price_per_100g_rub") is not None:
            warnings.append(
                "info:card_only_price: only a «Карта АШАН» loyalty price was returned without a regular price"
            )
        else:
            warnings.append("no_price: no usable everyday price on the card")
    warnings.extend(R.validate_offer(_validation_row(parsed), require_title=True))
    return warnings


def _cacheable_search(payload: Any) -> bool:
    try:
        parsed = parser.parse_search_payload(payload)
        if parsed["status"] == "empty":
            return True
        if parsed["status"] != "ok":
            return False
        items: list[AuchanProductOut] = parsed["items"]
        if not items or all(not it.title for it in items):
            return False
        return not R.health_warnings(_search_warnings(items))
    except Exception:
        return False


def _cacheable_card(payload: Any, slug: str) -> bool:
    try:
        parsed = parser.parse_card_payload(payload, fallback_slug=slug, expected_slug=slug)
        if parsed is None or not parsed.get("title"):
            return False
        return not R.health_warnings(_card_warnings(parsed))
    except Exception:
        return False


# END_BLOCK_VALIDATION
# START_BLOCK_TOOLS


@mcp.tool(
    name="auchan_search",
    annotations=ToolAnnotations(
        title="Auchan Grocery Search",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def auchan_search(
    query: Annotated[
        str,
        Field(
            min_length=2,
            max_length=200,
            description="Russian or Latin grocery query, e.g. 'молоко 3.2%', 'кофе молотый', or 'сыр маасдам'.",
        ),
    ],
    limit: Annotated[
        int,
        Field(default=20, ge=1, le=60, description="Maximum matching products to return from the search batch."),
    ] = 20,
    merchant_id: Annotated[
        int | None,
        Field(
            default=None,
            ge=1,
            le=99999,
            description="Optional Auchan hypermarket store merchantId (defaults to 3 = Moscow Marfino).",
        ),
    ] = None,
    ctx: Context | None = None,
) -> AuchanSearchResponse:
    """Search Auchan (auchan.ru) grocery hypermarket catalog over anonymous HTTPS JSON.

    Returns regular non-card prices (`price_rub`), separate «Карта АШАН» loyalty-card
    prices (`card_price_rub`), separate per-100g weighed deli prices
    (`price_per_100g_rub`), normalized per-kg/per-L unit prices (`unit_price_rub`),
    cashback/progressive bulk badges, and store stock status.

    Never promotes loyalty-card prices or per-100g deli prices into `price_rub`;
    missing, zero, or out-of-stock prices are None — never 0. Zero matches return
    an empty healthy response with `info:no_results` in meta.warnings.

    Full field list and error codes: `guide://auchan/auchan_search`.
    """
    text = (query or "").strip()
    if len(text) < 2:
        raise_tool_error(BadRequestError("query must be at least 2 characters"))
    mid = _resolve_merchant_id(merchant_id)
    url = f"{SEARCH_API_URL}?{urllib.parse.urlencode({'merchantId': mid, 'page': 1, 'perPage': 60})}"
    cache_key = f"search:{mid}:{text.lower()}"

    log_event("auchan_search.start", query=text, limit=limit, merchant_id=mid)
    try:
        payload = await _fetch_json(
            "POST",
            url,
            "auchan_search",
            cache_key=cache_key,
            validator=_cacheable_search,
            json_body={"query": text},
        )
        parsed = parser.parse_search_payload(payload)
        if parsed["status"] == "drift":
            raise_tool_error(
                ParserDriftError(
                    "auchan_search: expected Auchan /v1/search items/products shape was absent",
                    provider="auchan",
                )
            )
        raw_items: list[AuchanProductOut] = parsed["items"]
        items: list[AuchanProductOut] = []
        seen: set[str] = set()
        for item in raw_items:
            if len(items) >= limit:
                break
            key = item.code or item.offer_id
            if key:
                if key in seen:
                    continue
                seen.add(key)
            items.append(item)

        warnings: list[str] = []
        if parsed["status"] == "empty" or not items:
            warnings.append(f"info:no_results: Auchan found no products for {text!r}")
        else:
            warnings.extend(_search_warnings(items))

        log_event("auchan_search.done", query=text, merchant_id=mid, returned=len(items), total=parsed["total"])
        return AuchanSearchResponse(
            query=text,
            merchant_id=mid,
            total_available=parsed["total"],
            returned=len(items),
            items=items,
            meta=MetaOut(
                source="auchan_search",
                healthy=not R.health_warnings(warnings),
                warnings=R.bound_warnings(warnings),
                extraction="v1_search",
            ),
        )
    except ToolError:
        raise
    except Exception as exc:
        log_event("auchan_search.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"auchan_search failed: {exc}"), provider="auchan")


@mcp.tool(
    name="auchan_card",
    annotations=ToolAnnotations(
        title="Auchan Product Card",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def auchan_card(
    slug_or_url: Annotated[
        str,
        Field(
            min_length=1,
            max_length=300,
            description=(
                "Auchan product slug (e.g. 'moloko-m-ultrapasterizovannoe-3-2-950-g') or full URL on "
                "https://www.auchan.ru/product/<slug>/ — take `code` from auchan_search results."
            ),
        ),
    ],
    merchant_id: Annotated[
        int | None,
        Field(
            default=None,
            ge=1,
            le=99999,
            description="Optional Auchan hypermarket store merchantId (defaults to 3 = Moscow Marfino).",
        ),
    ] = None,
    ctx: Context | None = None,
) -> AuchanCardResponse:
    """Fetch full detail for one Auchan grocery product: prices, unit price, nutrition, specs, stock.

    Read-only anonymous HTTPS read of ``/v1/catalog/product-detail``. Input is
    strictly shape- and host-validated on ``www.auchan.ru`` / ``auchan.ru`` before
    any network request.

    Regular non-card `price_rub` stays strictly separate from conditional
    «Карта АШАН» `card_price_rub` and weighed per-100g `price_per_100g_rub`.
    Missing, zero, or out-of-stock prices are None — never 0.

    Full field list and error codes: `guide://auchan/auchan_card`.
    """
    slug = parser.extract_slug(slug_or_url)
    if not slug:
        raise_tool_error(
            BadRequestError(
                f"invalid slug_or_url {slug_or_url!r}: expected an Auchan product slug or https://www.auchan.ru/product/<slug>/ URL"
            )
        )
    mid = _resolve_merchant_id(merchant_id)
    url = f"{DETAIL_API_URL}?{urllib.parse.urlencode({'code': slug, 'merchantId': mid})}"
    cache_key = f"card:{mid}:{slug}"

    log_event("auchan_card.start", slug=slug, merchant_id=mid)
    try:
        payload = await _fetch_json(
            "GET",
            url,
            "auchan_card",
            cache_key=cache_key,
            validator=lambda body: _cacheable_card(body, slug),
        )
        parsed = parser.parse_card_payload(payload, fallback_slug=slug, expected_slug=slug)
        if parsed is None:
            raise_tool_error(
                ParserDriftError(
                    f"auchan_card: product detail missing title/code or mismatched slug for slug={slug!r}",
                    provider="auchan",
                )
            )
        warnings = _card_warnings(parsed)
        log_event("auchan_card.done", slug=slug, merchant_id=mid, price=parsed.get("price_rub"), warnings=len(warnings))
        return AuchanCardResponse(
            merchant_id=mid,
            **parsed,
            meta=MetaOut(
                source="auchan_card",
                healthy=not R.health_warnings(warnings),
                warnings=R.bound_warnings(warnings),
                extraction="v1_product_detail",
            ),
        )
    except ToolError:
        raise
    except Exception as exc:
        log_event("auchan_card.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"auchan_card failed: {exc}"), provider="auchan")


# END_BLOCK_TOOLS
# START_BLOCK_SELFCHECK


# CLI-only drift canary: ``marketplace-mcp doctor`` imports and calls auchan_selfcheck()
# directly. Deliberately NOT registered as an MCP tool.
async def auchan_selfcheck(ctx: Context | None = None) -> AuchanSelfcheckResponse:
    """Probe Auchan /v1/search and /v1/catalog/product-detail and return a tri-state verdict."""
    log_event("auchan_selfcheck.start")
    checks: dict[str, AuchanSelfcheckEntry] = {}
    probe_slug: str | None = None

    token = _BYPASS_CACHE.set(True)
    try:
        try:
            search = await auchan_search(query=_settings.selfcheck_query, limit=5, ctx=None)
            priced = [item for item in search.items if item.price_rub is not None]
            reason = R.price_gate(len(search.items), len(priced))
            if reason is None and not search.items:
                reason = "empty_search"
            elif reason is None and not search.meta.healthy:
                reason = "unhealthy"
            healthy = bool(search.items) and bool(priced) and search.meta.healthy
            notes = [] if healthy else (list(search.meta.warnings) or ["search parsed but produced no priced items"])
            checks["search"] = AuchanSelfcheckEntry.model_validate(
                {
                    "state": "healthy" if healthy else "drift",
                    "detail": (
                        f"merchant_id={search.merchant_id} returned={search.returned} "
                        f"total={search.total_available} priced={len(priced)}"
                    ),
                    "notes": notes,
                    "reason": reason,
                    "priced": len(priced),
                }
            )
            for item in search.items:
                if item.code and item.price_rub is not None:
                    probe_slug = item.code
                    break
            if not probe_slug:
                for item in search.items:
                    if item.code:
                        probe_slug = item.code
                        break
        except Exception as exc:
            err_entry = R.selfcheck_error_entry(exc, baseline=_settings.selfcheck_query)
            err_entry["detail"] = _redact(str(exc))[:200]
            checks["search"] = AuchanSelfcheckEntry.model_validate(err_entry)

        if probe_slug:
            try:
                card = await auchan_card(slug_or_url=probe_slug, ctx=None)
                healthy = bool(card.title) and card.price_rub is not None and card.meta.healthy
                notes = (
                    [] if healthy else (list(card.meta.warnings) or ["card parsed but lacked title or everyday price"])
                )
                checks["card"] = AuchanSelfcheckEntry.model_validate(
                    {
                        "state": "healthy" if healthy else "drift",
                        "detail": f"title={card.title[:35]!r} price={card.price_rub} in_stock={card.in_stock}",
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
                err_entry = R.selfcheck_error_entry(exc, baseline=probe_slug)
                err_entry["detail"] = _redact(str(exc))[:200]
                checks["card"] = AuchanSelfcheckEntry.model_validate(err_entry)
        else:
            checks["card"] = AuchanSelfcheckEntry.model_validate(
                {
                    "state": "inconclusive",
                    "detail": "skipped: search returned no product slug to probe",
                    "notes": ["card probe depends on a live slug from search"],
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

    log_event("auchan_selfcheck.done", status=status, checks=len(checks))
    return AuchanSelfcheckResponse(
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
