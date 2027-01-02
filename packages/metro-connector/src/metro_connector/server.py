"""Metro Cash & Carry Russia (online.metro-cc.ru) MCP connector.

Metro's public GraphQL endpoint (``https://supergraph.metro-cc.ru/graphql``)
answers catalog search, single-product detail, wholesale quantity tiers, and
anonymized product reviews over anonymous plain HTTPS — no credentials, no TLS
impersonation, no Chrome. Verified live 2026-12-03.

Data-truth invariants:
  - ``price_rub`` is ALWAYS the single-unit online price (1 piece or 1 weighed
    pack). Wholesale tiers («от N шт» / «от N кг») stay strictly in
    ``wholesale_tiers`` / ``wholesale_price_rub`` / ``wholesale_min_qty``.
  - In-store Metro TC prices stay strictly in ``offline_price_rub``.
  - Missing, zero, or out-of-stock prices are ``None``, never ``0``.
  - Reviews never request or expose ``phone``, ``user_name``, or ``partner_name``
    (R-NO-PERSONAL-DATA).
  - Fetch host (``supergraph.metro-cc.ru``) is rejected as a user URL input;
    only ``online.metro-cc.ru`` / ``www.metro-cc.ru`` / ``metro-cc.ru`` product
    URLs, bare slugs, or positive numeric article IDs are accepted.
  - Only validated healthy payloads enter ``_cache`` (R-CACHE-VALIDATED).

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC. Use
``log_event`` (stderr).
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose read-only Metro grocery search, product cards (with wholesale tiers and reviews), and CLI selfcheck.
# SCOPE: Paced bounded GraphQL HTTPS reads, strict article/slug/page-host validation, validated caching, tri-state selfcheck.
# DEPENDS: FastMCP; httpx; mcp_core grocery_location/transport/cache/errors/http/logging/output_schema/pacing/redact/resilience/resources/tracing; parser; models_output; settings.
# LINKS: M-METRO; M-METRO-PARSER; M-HTTP-TIER; M-TRACING; R-TRACING.stages; R-NO-FABRICATION; R-INPUT-TRUST; R-NO-PERSONAL-DATA; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; R-STDOUT; R-GROCERY-LOCATION.evidence.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _checked_card: Withhold conflicting store quotes from the response and cache.
# _search_warnings: Validate the quoted points against the requested store before returning or caching results.
# _request_raw: Bounded retried POST helper for supergraph.metro-cc.ru/graphql (no retry on 429/4xx).
# _decode_json: Classify HTTP status and JSON syntax into typed ToolErrors.
# metro_search: Paginated Metro GraphQL search with single-unit vs wholesale-tier separation.
# metro_card: Full Metro product card by article, slug, or online.metro-cc.ru product URL.
# metro_selfcheck: CLI-only tri-state drift canary chaining search into card.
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
from mcp_core.grocery_location import store_quote_warnings
from mcp_core.http import parse_retry_after
from mcp_core.logging import log_event
from mcp_core.output_schema import apply_compact_output_schemas
from mcp_core.pacing import host_cooldowns, normalize_host
from mcp_core.redact import redact_error_text as _redact
from mcp_core.resources import register_reference_resources
from mcp_core.tracing import span
from mcp_core.transport import (
    DEFAULT_USER_AGENT,
    RETRYABLE_STATUSES,
    BodyTooLargeError,
    RateLimiter,
    build_client,
    proxy_from_env,
    read_capped_text,
)
from mcp_core.transport.http_tier import http_attempt
from pydantic import Field

from metro_connector import parser
from metro_connector.models_output import (
    MetaOut,
    MetroCardResponse,
    MetroProductOut,
    MetroSearchResponse,
    MetroSelfcheckEntry,
    MetroSelfcheckResponse,
)
from metro_connector.settings import get_settings

_settings = get_settings()

SERVER_VERSION = "3.1.2"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

SITE_BASE = parser.SITE_BASE
GRAPHQL_URL = parser.GRAPHQL_URL
API_HOST = "supergraph.metro-cc.ru"
DEFAULT_429_COOLDOWN_S = 30.0

HEADERS = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
    "Origin": SITE_BASE,
    "Referer": f"{SITE_BASE}/",
}

_SEARCH_QUERY = """
query SearchProducts($text: String!, $storeId: Int!, $from: Int!, $size: Int!, $sort: Sort) {
  search(text: $text) {
    products(storeId: $storeId, from: $from, size: $size, sort: $sort) {
      total
      is_zero_tc
      products {
        id
        article
        name
        slug
        url
        rating
        images
        manufacturer { name }
        packing { size type }
        stocks(allStocks: false) {
          store_id
          value
          text
          eshop_availability
          cashback_percentage
          vat
          prices {
            price
            old_price
            is_promo
            discount
            levels { count price }
            online_levels { count price discount }
            offline { price old_price offline_discount offline_promo }
          }
          prices_per_unit {
            price
            old_price
          }
        }
      }
    }
  }
}
"""

# Deliberately omits Review.phone, Review.user_name, Review.partner_name (R-NO-PERSONAL-DATA).
_CARD_QUERY = """
query ProductDetail($storeId: Int!, $field: String!, $value: String!) {
  search(text: "") {
    products(
      storeId: $storeId
      from: 0
      size: 2
      showAllActiveProducts: true
      fieldFilters: [{ field: $field, value: $value }]
    ) {
      total
      products {
        id
        article
        name
        slug
        url
        description
        barcodes
        rating
        images
        category { name }
        manufacturer { name }
        packing { size type }
        attributes { name text }
        Reviews(from: 0, size: 5) {
          total
          totalReviews
          rating { avg }
          reviews { id rating review admin_answer created_at }
        }
        stocks(allStocks: false) {
          store_id
          value
          text
          eshop_availability
          cashback_percentage
          vat
          prices {
            price
            old_price
            is_promo
            discount
            levels { count price }
            online_levels { count price discount }
            offline { price old_price offline_discount offline_promo }
          }
          prices_per_unit {
            price
            old_price
          }
        }
      }
    }
  }
}
"""

mcp = FastMCP(
    name="metro-connector",
    version=SERVER_VERSION,
    instructions=(
        "Every tool's full field list and error codes are MCP resources (`guide://<source>/<tool>`); "
        "all error codes together are `marketplace://errors`."
    ),
)

_limiter = RateLimiter(min_gap_s=_settings.min_gap)
_cache: TTLCache[Any] = TTLCache(ttl_s=_settings.cache_ttl, max_entries=128)
_BYPASS_CACHE: ContextVar[bool] = ContextVar("_metro_bypass_cache", default=False)


def _proxy() -> str | None:
    return (_settings.proxy.get_secret_value() or "").strip() or proxy_from_env("METRO_PROXY")


def _resolve_store_id(store_id: int | None) -> int:
    if store_id is None:
        return _settings.store_id
    if isinstance(store_id, bool) or not isinstance(store_id, int) or not (1 <= store_id <= 99999):
        raise_tool_error(BadRequestError(f"invalid store_id {store_id!r}: expected integer 1..99999"))
    return store_id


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
    """Bounded retried GraphQL POST on supergraph.metro-cc.ru (no retry on 429/4xx)."""
    host = normalize_host(urllib.parse.urlsplit(url).hostname or "") or API_HOST
    active = host_cooldowns().active(host)
    if active is not None:
        raise_tool_error(RateLimitedError("metro", retry_after_s=round(active.remaining_s, 1)))
    attempt = 0
    last_exc: Exception | None = None
    last_result: tuple[int, str] | None = None
    client = build_client(timeout_s=_settings.timeout, headers=HEADERS, proxy=_proxy())
    async with client:
        while attempt <= _settings.net_retries:
            await _limiter.wait()
            try:
                with http_attempt(attempt, provider="metro") as stage:
                    request = client.build_request(method, url, json=json_body)
                    response = await client.send(request, stream=True)
                    try:
                        stage.http_status(response.status_code)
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
    if status == 429:
        active = host_cooldowns().active(API_HOST)
        retry_after_s = round(active.remaining_s, 1) if active is not None else None
        raise_tool_error(RateLimitedError("metro", retry_after_s=retry_after_s))
    if status in (401, 403):
        raise_tool_error(
            TransportDownError(f"{label}: upstream refused HTTP {status}", provider="metro", status_code=status)
        )
    if status >= 500:
        raise_tool_error(TransportDownError(f"{label}: upstream HTTP {status}", provider="metro", status_code=status))
    if status != 200:
        raise_tool_error(TransportDownError(f"{label}: unexpected HTTP {status}", provider="metro", status_code=status))
    with span("response.decode"):
        if not text.strip():
            raise_tool_error(TransportDownError(f"{label}: empty response body", provider="metro"))
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise_tool_error(ParserDriftError(f"{label}: invalid JSON payload ({exc.msg})", provider="metro"))


async def _post_graphql(
    label: str,
    *,
    query: str,
    variables: dict[str, Any],
    cache_key: str,
    validator: Any,
) -> Any:
    """POST GraphQL query with explicit TimeoutException handling and R-CACHE-VALIDATED caching."""

    async def fetch() -> Any:
        log_event(f"{label}.fetch", level=logging.DEBUG, logger_name=__name__, url=GRAPHQL_URL)
        try:
            status, text = await _request_raw(
                "POST",
                GRAPHQL_URL,
                json_body={"query": query, "variables": variables},
            )
        except httpx.TimeoutException as exc:
            detail = _redact(str(exc)).strip() or "(no message)"
            raise_tool_error(UpstreamTimeoutError(f"{label}: {type(exc).__name__}: {detail}", provider="metro"))
            raise AssertionError("unreachable") from exc  # pragma: no cover
        except (httpx.TransportError, BodyTooLargeError) as exc:
            detail = _redact(str(exc)).strip() or "(no message)"
            raise_tool_error(TransportDownError(f"{label}: {type(exc).__name__}: {detail}", provider="metro"))
            raise AssertionError("unreachable") from exc  # pragma: no cover
        return _decode_json(status, text, label)

    if _BYPASS_CACHE.get():
        return await fetch()
    return await _cache.get_or_fetch(cache_key, fetch, cache_if=validator)


# END_BLOCK_HTTP_FETCH
# START_BLOCK_VALIDATION


def _checked_card(card: dict[str, Any], store_id: int) -> tuple[dict[str, Any], list[str]]:
    warnings = store_quote_warnings("metro", store_id, [card.get("quoted_store_id")])
    if warnings:
        # Follow-ups can compare price_rub directly, without looking at meta.healthy.
        card = parser.without_stock_quote(card)
    elif card.get("price_rub") is None:
        if card.get("in_stock") is False:
            warnings.append("info:out_of_stock_no_price: item is unavailable or out of stock at this Metro store")
        else:
            warnings.append("no_price: no usable single-unit online price on the card")
    warnings.extend(R.validate_offer(card, require_title=True))
    return card, warnings


def _search_warnings(items: list[MetroProductOut], store_id: int) -> list[str]:
    if not items:
        return []
    rows = [it.model_dump() for it in items]
    active_rows = [row for row in rows if row.get("in_stock") is not False]
    warnings = store_quote_warnings("metro", store_id, (it.quoted_store_id for it in items))
    warnings.extend(R.validate_items(rows, require_title=True, absent_price=None))
    if active_rows:
        if all(R.coerce_price(row.get("price_rub")) is None for row in active_rows):
            warnings.append("no_prices_on_page")
    else:
        warnings.append(f"info:all_out_of_stock: all {len(items)} matching items are unavailable at this Metro store")
    return warnings


def _cacheable_search(payload: Any, *, store_id: int) -> bool:
    try:
        parsed = parser.parse_search_payload(payload)
        if parsed["status"] == "empty":
            return True
        if parsed["status"] != "ok":
            return False
        items: list[MetroProductOut] = parsed["items"]
        if not items or all(not it.title for it in items):
            return False
        return not R.health_warnings(_search_warnings(items, store_id))
    except Exception:
        return False


def _cacheable_card(payload: Any, field_name: str, field_value: str, *, store_id: int) -> bool:
    try:
        parsed = parser.parse_card_payload(payload, expected_field=field_name, expected_value=field_value)
        if parsed["status"] != "ok" or not parsed["card"]:
            return False
        _, warnings = _checked_card(parsed["card"], store_id)
        return not R.health_warnings(warnings)
    except Exception:
        return False


# END_BLOCK_VALIDATION
# START_BLOCK_TOOLS


@mcp.tool(
    name="metro_search",
    annotations=ToolAnnotations(
        title="Metro Cash & Carry Search",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def metro_search(
    query: Annotated[
        str,
        Field(
            min_length=2,
            max_length=200,
            description="Russian or Latin grocery query, e.g. 'молоко 3.2%', 'кофе молотый', or 'сыр маасдам'.",
        ),
    ],
    page: Annotated[int, Field(default=1, ge=1, le=20, description="1-based result page number.")] = 1,
    limit: Annotated[
        int, Field(default=20, ge=1, le=50, description="Maximum matching products to return per page.")
    ] = 20,
    sort: Annotated[
        str,
        Field(
            default="relevance",
            description="Sort order: 'relevance', 'price_asc', 'price_desc', 'popularity', 'discount', 'rating', or 'name'.",
        ),
    ] = "relevance",
    store_id: Annotated[
        int | None,
        Field(
            default=None,
            ge=1,
            le=99999,
            description="Optional Metro TC storeId (defaults to 10 = Moscow default trade center).",
        ),
    ] = None,
    ctx: Context | None = None,
) -> MetroSearchResponse:
    """Search Metro Cash & Carry Russia (online.metro-cc.ru) over anonymous HTTPS GraphQL.

    Returns single-unit online prices (`price_rub`) strictly separated from
    bulk/wholesale quantity tiers (`wholesale_price_rub`, `wholesale_min_qty`,
    `wholesale_tiers`, e.g. «от 3 шт» / «от 12 шт») and in-store TC prices
    (`offline_price_rub`), plus normalized per-kg/per-L unit prices.

    Never promotes wholesale tiers or offline-only prices into `price_rub`;
    missing, zero, or out-of-stock prices are None — never 0. Zero matches return
    an empty healthy response with `info:no_results` in meta.warnings.

    Full field list and error codes: `guide://metro/metro_search`.
    """
    text = (query or "").strip()
    if len(text) < 2:
        raise_tool_error(BadRequestError("query must be at least 2 characters"))
    gql_sort = parser.normalize_sort(sort)
    if gql_sort is None:
        raise_tool_error(
            BadRequestError(
                f"unsupported sort {sort!r}: valid values are relevance, price_asc, price_desc, popularity, discount, rating, name"
            )
        )
    sid = _resolve_store_id(store_id)
    offset = (page - 1) * limit
    cache_key = f"search:{sid}:{gql_sort}:{page}:{limit}:{text.lower()}"

    log_event("metro_search.start", query=text, store_id=sid, page=page, limit=limit, sort=gql_sort)
    try:
        payload = await _post_graphql(
            "metro_search",
            query=_SEARCH_QUERY,
            variables={"text": text, "storeId": sid, "from": offset, "size": limit, "sort": gql_sort},
            cache_key=cache_key,
            validator=lambda body: _cacheable_search(body, store_id=sid),
        )
        with span("extract"):
            parsed = parser.parse_search_payload(payload)
            if parsed["status"] == "drift":
                raise_tool_error(
                    ParserDriftError(
                        "metro_search: expected Metro GraphQL search.products shape was absent or returned errors",
                        provider="metro",
                    )
                )
        raw_items: list[MetroProductOut] = parsed["items"]
        items: list[MetroProductOut] = []
        seen: set[str] = set()
        for item in raw_items:
            if len(items) >= limit:
                break
            key = item.article or item.slug
            if key:
                if key in seen:
                    continue
                seen.add(key)
            items.append(item)

        total: int | None = parsed["total"]
        has_next = total is not None and (offset + len(items)) < total
        warnings: list[str] = []
        if parsed["status"] == "empty" or not items:
            warnings.append(f"info:no_results: Metro found no products for {text!r}")
        else:
            warnings.extend(_search_warnings(items, sid))

        log_event("metro_search.done", query=text, store_id=sid, returned=len(items), total=total)
        return MetroSearchResponse(
            query=text,
            store_id=sid,
            page=page,
            total_available=total,
            has_next_page=has_next,
            returned=len(items),
            items=items,
            meta=MetaOut(
                source="metro_search",
                healthy=not R.health_warnings(warnings),
                warnings=R.bound_warnings(warnings),
                extraction="graphql_search",
            ),
        )
    except ToolError:
        raise
    except Exception as exc:
        log_event("metro_search.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"metro_search failed: {exc}"), provider="metro")


@mcp.tool(
    name="metro_card",
    annotations=ToolAnnotations(
        title="Metro Cash & Carry Product Card",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def metro_card(
    item_id_or_url: Annotated[
        str,
        Field(
            min_length=1,
            max_length=300,
            description=(
                "Metro numeric article (e.g. '116033'), product slug (e.g. '3-2-prof-line-ekoniva-bzmzh-1l'), "
                "or full URL on https://online.metro-cc.ru/products/<slug> — take article or slug from metro_search."
            ),
        ),
    ],
    store_id: Annotated[
        int | None,
        Field(
            default=None,
            ge=1,
            le=99999,
            description="Optional Metro TC storeId (defaults to 10 = Moscow default trade center).",
        ),
    ] = None,
    ctx: Context | None = None,
) -> MetroCardResponse:
    """Fetch full detail for one Metro product: single-unit price, wholesale tiers, specs, barcodes, reviews.

    Read-only anonymous HTTPS GraphQL read. Input is strictly shape- and
    host-validated on ``online.metro-cc.ru`` / ``www.metro-cc.ru`` / ``metro-cc.ru``
    before any network request (fetch-only API hosts are rejected).

    Single-unit online `price_rub` stays strictly separate from bulk/wholesale
    tiers (`wholesale_tiers`, `wholesale_price_rub`) and in-store TC prices
    (`offline_price_rub`). Reviews strip all personal author/phone fields.

    Full field list and error codes: `guide://metro/metro_card`.
    """
    extracted = parser.extract_item(item_id_or_url)
    if extracted is None:
        raise_tool_error(
            BadRequestError(
                f"invalid item_id_or_url {item_id_or_url!r}: expected a Metro numeric article, slug, or https://online.metro-cc.ru/products/<slug> URL"
            )
        )
    field_name, field_value = extracted
    sid = _resolve_store_id(store_id)
    cache_key = f"card:{sid}:{field_name}:{field_value}"

    log_event("metro_card.start", field=field_name, value=field_value, store_id=sid)
    try:
        payload = await _post_graphql(
            "metro_card",
            query=_CARD_QUERY,
            variables={"storeId": sid, "field": field_name, "value": field_value},
            cache_key=cache_key,
            validator=lambda body: _cacheable_card(body, field_name, field_value, store_id=sid),
        )
        with span("extract"):
            parsed = parser.parse_card_payload(payload, expected_field=field_name, expected_value=field_value)
            if parsed["status"] == "not_found":
                raise_tool_error(
                    NotFoundError(f"metro_card: product not found for {field_name}={field_value!r}", provider="metro")
                )
            if parsed["status"] != "ok" or not parsed["card"]:
                raise_tool_error(
                    ParserDriftError(
                        f"metro_card: expected Metro GraphQL product payload was absent or mismatched for {field_name}={field_value!r}",
                        provider="metro",
                    )
                )
        card, warnings = _checked_card(parsed["card"], sid)
        log_event("metro_card.done", article=card.get("article"), store_id=sid, price=card.get("price_rub"))
        return MetroCardResponse(
            store_id=sid,
            **card,
            meta=MetaOut(
                source="metro_card",
                healthy=not R.health_warnings(warnings),
                warnings=R.bound_warnings(warnings),
                extraction="graphql_card",
            ),
        )
    except ToolError:
        raise
    except Exception as exc:
        log_event("metro_card.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"metro_card failed: {exc}"), provider="metro")


# END_BLOCK_TOOLS
# START_BLOCK_SELFCHECK


# CLI-only drift canary: ``marketplace-mcp doctor`` imports and calls metro_selfcheck()
# directly. Deliberately NOT registered as an MCP tool.
async def metro_selfcheck(ctx: Context | None = None) -> MetroSelfcheckResponse:
    """Probe Metro GraphQL search and product card parsing and return a tri-state verdict."""
    log_event("metro_selfcheck.start")
    checks: dict[str, MetroSelfcheckEntry] = {}
    probe_target: str | None = None

    token = _BYPASS_CACHE.set(True)
    try:
        try:
            search = await metro_search(query=_settings.selfcheck_query, page=1, limit=5, ctx=None)
            priced = [item for item in search.items if item.price_rub is not None]
            reason = R.price_gate(len(search.items), len(priced))
            if reason is None and not search.items:
                reason = "empty_search"
            elif reason is None and not search.meta.healthy:
                reason = "unhealthy"
            healthy = bool(search.items) and bool(priced) and search.meta.healthy
            notes = [] if healthy else (list(search.meta.warnings) or ["search parsed but produced no priced items"])
            checks["search"] = MetroSelfcheckEntry.model_validate(
                {
                    "state": "healthy" if healthy else "drift",
                    "detail": (
                        f"store_id={search.store_id} returned={search.returned} "
                        f"total={search.total_available} priced={len(priced)}"
                    ),
                    "notes": notes,
                    "reason": reason,
                    "priced": len(priced),
                }
            )
            for item in search.items:
                if (item.slug or item.article) and item.price_rub is not None:
                    probe_target = item.slug or item.article
                    break
            if not probe_target:
                for item in search.items:
                    if item.slug or item.article:
                        probe_target = item.slug or item.article
                        break
        except Exception as exc:
            err_entry = R.selfcheck_error_entry(exc, baseline=_settings.selfcheck_query)
            err_entry["detail"] = _redact(str(exc))[:200]
            checks["search"] = MetroSelfcheckEntry.model_validate(err_entry)

        if probe_target:
            try:
                card = await metro_card(item_id_or_url=probe_target, ctx=None)
                healthy = bool(card.title) and card.price_rub is not None and card.meta.healthy
                notes = (
                    []
                    if healthy
                    else (list(card.meta.warnings) or ["card parsed but lacked title or single-unit price"])
                )
                checks["card"] = MetroSelfcheckEntry.model_validate(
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
                err_entry = R.selfcheck_error_entry(exc, baseline=probe_target)
                err_entry["detail"] = _redact(str(exc))[:200]
                checks["card"] = MetroSelfcheckEntry.model_validate(err_entry)
        else:
            checks["card"] = MetroSelfcheckEntry.model_validate(
                {
                    "state": "inconclusive",
                    "detail": "skipped: search returned no product slug or article to probe",
                    "notes": ["card probe depends on a live slug or article from search"],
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

    log_event("metro_selfcheck.done", status=status, checks=len(checks))
    return MetroSelfcheckResponse(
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
