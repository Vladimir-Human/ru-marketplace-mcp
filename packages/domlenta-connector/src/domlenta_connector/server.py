"""DOM Лента / ex-OBI (new.domlenta.ru) MCP connector.

OBI Russia rebranded in 2026 to DOM Лента (``obi.ru`` redirects 301 to
``domlenta.ru`` -> ``new.domlenta.ru``). While legacy ``domlenta.ru`` sits
behind QRATOR 401, the live storefront ``https://new.domlenta.ru`` exposes an
anonymous public REST JSON endpoint verified live on 2026-12-04:

  - ``POST https://new.domlenta.ru/api/v1/catalog/offers:search/``
    (accepts ``filter.query`` for text search and ``filter.product_id`` for cards).

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC.
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose read-only DOM Лента (ex-OBI) DIY catalog search, product card, and CLI-only tri-state selfcheck.
# SCOPE: Anonymous paced HTTPS POST reads with host cooldowns, validated TTL cache, and pure parsing in parser.py.
# DEPENDS: FastMCP; httpx; mcp_core cache/errors/http/logging/output_schema/pacing/redact/resilience/resources/transport; parser; models_output; settings.
# LINKS: M-DOMLENTA; M-HTTP-TIER; M-PACING; M-CACHE; M-RESILIENCE; R-DOMLENTA-CONNECTOR; R-NO-FABRICATION; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _post_json_with_retries: Bounded, paced POST JSON read enforcing host_cooldowns, strict no-retry on 429, and byte caps.
# _classify_and_decode: Map HTTP/WAF statuses onto typed ToolErrors and decode JSON.
# _search_warnings/_card_warnings: Compute health and info warnings (all-OOS stays healthy=True).
# _cacheable_search/_cacheable_card: Admit only healthy parsed payloads into TTL cache.
# _run_search/_run_card: Shared tool and uncached selfcheck execution paths.
# domlenta_search: MCP tool searching DOM Лента's DIY catalog.
# domlenta_card: MCP tool reading one DOM Лента product offer by product_id or URL.
# domlenta_selfcheck: CLI-only tri-state drift canary chaining uncached search -> card; not an MCP tool.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
import uuid
from typing import Annotated, Any, Literal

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
from mcp_core.http import parse_retry_after
from mcp_core.logging import log_event
from mcp_core.output_schema import apply_compact_output_schemas
from mcp_core.pacing import Pacer, host_cooldowns
from mcp_core.redact import redact_error_text as _redact
from mcp_core.resources import register_reference_resources
from mcp_core.transport.http_tier import (
    DEFAULT_USER_AGENT,
    RETRYABLE_STATUSES,
    BodyTooLargeError,
    build_client,
    proxy_from_env,
    read_capped_text,
)
from pydantic import Field

from domlenta_connector import parser
from domlenta_connector.models_output import (
    DomlentaCardResponse,
    DomlentaProduct,
    DomlentaSearchResponse,
    DomlentaSelfcheckEntry,
    DomlentaSelfcheckResponse,
    MetaOut,
)
from domlenta_connector.settings import get_settings

# START_BLOCK_RUNTIME_STATE
_settings = get_settings()

SERVER_VERSION = "2.12.0"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

FETCH_HOST = "new.domlenta.ru"
OFFERS_SEARCH_URL = f"{parser.SITE_BASE}/api/v1/catalog/offers:search/"
DEFAULT_429_COOLDOWN_S = 30.0
_DEVICE_ID = str(uuid.uuid4())

HEADERS = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ru-RU,ru;q=0.9",
    "Origin": parser.SITE_BASE,
    "Referer": f"{parser.SITE_BASE}/",
}

SortOption = Literal["relevance", "price_asc", "popular", "name"]
_SORT_VALUES: dict[str, str] = {
    "relevance": "relevance",
    "price_asc": "price",
    "popular": "popular",
    "name": "name",
}

mcp = FastMCP(
    name="domlenta-connector",
    version=SERVER_VERSION,
    instructions=(
        "DOM Лента / ex-OBI (new.domlenta.ru) DIY and home improvement catalog: search and product cards. "
        "Every tool's full field list and error codes are MCP resources (`guide://<source>/<tool>`); "
        "all error codes together are `marketplace://errors`."
    ),
)

_min_gap = _settings.min_gap
_pacer = Pacer(_min_gap)
_cache: TTLCache[Any] = TTLCache(ttl_s=_settings.cache_ttl, max_entries=256)


def _proxy() -> str | None:
    return (_settings.proxy.get_secret_value() or "").strip() or proxy_from_env("DOMLENTA_PROXY")


# END_BLOCK_RUNTIME_STATE


# START_BLOCK_TRANSPORT
async def _post_json_with_retries(
    client: httpx.AsyncClient,
    url: str,
    *,
    payload: dict[str, Any],
    max_bytes: int,
    retries: int,
    backoff_s: float,
) -> tuple[int, str, float | None]:
    """POST read-only catalog JSON with host_cooldowns fast-fail, pacing, byte cap, and no 429 retry."""
    active = host_cooldowns().active(FETCH_HOST)
    if active is not None:
        raise_tool_error(RateLimitedError("domlenta", retry_after_s=active.remaining_s))

    attempt = 0
    last_exc: Exception | None = None
    last_result: tuple[int, str, float | None] | None = None
    while attempt <= retries:
        await _pacer.wait(min_gap=_min_gap)
        try:
            request = client.build_request("POST", url, json=payload)
            response = await client.send(request, stream=True)
            try:
                limit = min(max_bytes, 64_000) if response.status_code >= 400 else max_bytes
                text = await read_capped_text(response, limit)
                retry_after = parse_retry_after(response.headers.get("retry-after"))
                result = (response.status_code, text, retry_after)
            finally:
                await response.aclose()

            if response.status_code == 429:
                return result
            if response.status_code in RETRYABLE_STATUSES and attempt < retries:
                last_result = result
                await asyncio.sleep(backoff_s * (2**attempt))
                attempt += 1
                continue
            return result
        except httpx.TransportError as exc:
            last_exc = exc
            if attempt == retries:
                break
            await asyncio.sleep(backoff_s * (2**attempt))
            attempt += 1
    if last_result is not None:
        return last_result
    raise last_exc if last_exc else RuntimeError("POST request failed without an exception")


def _raise_transport_exception(exc: Exception, label: str) -> None:
    detail = _redact(str(exc)).strip() or "(no message)"
    if isinstance(exc, httpx.TimeoutException):
        raise_tool_error(UpstreamTimeoutError(f"{label}: {type(exc).__name__}: {detail}", provider="domlenta"))
    raise_tool_error(TransportDownError(f"{label}: {type(exc).__name__}: {detail}", provider="domlenta"))


def _record_success() -> None:
    _pacer.record_success()
    host_cooldowns().clear(FETCH_HOST)
    host_cooldowns().clear_source("domlenta")


def _classify_and_decode(status: int, text: str, retry_after: float | None, label: str) -> Any:
    if status == 429:
        delay = retry_after if (retry_after is not None and retry_after > 0) else DEFAULT_429_COOLDOWN_S
        _pacer.record_refusal()
        host_cooldowns().record(FETCH_HOST, delay, reason="rate_limited", status_code=429)
        raise_tool_error(RateLimitedError("domlenta", retry_after_s=delay))
    if status in (401, 403) and parser.looks_like_challenge(text):
        _pacer.record_refusal()
        raise_tool_error(
            ChallengeRequiredError(
                f"{label}: blocked by anti-bot challenge (HTTP {status})",
                provider="domlenta",
                challenge_type="qrator",
            )
        )
    if status == 404:
        raise_tool_error(NotFoundError(f"{label}: resource not found (HTTP 404)", provider="domlenta"))
    if status >= 500 or status != 200:
        if status in (401, 403):
            _pacer.record_refusal()
        raise_tool_error(
            TransportDownError(f"{label}: upstream HTTP {status}", provider="domlenta", status_code=status)
        )
    if not text.strip():
        raise_tool_error(TransportDownError(f"{label}: empty response body", provider="domlenta", status_code=status))
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        if parser.looks_like_challenge(text):
            _pacer.record_refusal()
            raise_tool_error(
                ChallengeRequiredError(
                    f"{label}: blocked by anti-bot HTML wall",
                    provider="domlenta",
                    challenge_type="qrator",
                )
            )
        raise_tool_error(ParserDriftError(f"{label}: response was not valid JSON ({exc})", provider="domlenta"))
        raise AssertionError("unreachable") from exc  # pragma: no cover

    return data


# END_BLOCK_TRANSPORT


# START_BLOCK_VALIDATED_CACHE
def _to_product(row: dict[str, Any]) -> DomlentaProduct:
    return DomlentaProduct(
        product_id=row["product_id"],
        offer_id=row["offer_id"],
        vendor_code=row["vendor_code"],
        title=row["title"],
        brand=row["brand"],
        price_rub=row["price_rub"],
        price_unit=row["price_unit"],
        old_price_rub=row["old_price_rub"],
        discount_percent=row["discount_percent"],
        secondary_price_rub=row["secondary_price_rub"],
        secondary_price_unit=row["secondary_price_unit"],
        club_price_rub=row["club_price_rub"],
        in_stock=row["in_stock"],
        stock_qty=row["stock_qty"],
        stores_in_stock=row["stores_in_stock"],
        category_path=row["category_path"],
        url=row["url"],
        image=row["image"],
    )


def _search_warnings(payload: Any, items: list[DomlentaProduct], query_text: str) -> list[str]:
    warnings: list[str] = []
    if not items:
        warnings.append(f"info:no_results: DOM Лента found nothing for {query_text!r}")
        return warnings
    drift = R.shape_drift_warning(payload, parser.SEARCH_REQUIRED_FAMILIES, source="domlenta_search")
    if drift:
        warnings.append(drift)
    validated_rows = [
        {**item.model_dump(), "price_rub": item.club_price_rub}
        if (item.in_stock is not False and item.price_rub is None and item.club_price_rub is not None)
        else item
        for item in items
    ]
    warnings.extend(R.validate_items(validated_rows, require_title=True))
    in_stock_items = [item for item in items if item.in_stock is not False]
    if not in_stock_items:
        warnings.append("info:all_out_of_stock: every matching item is currently unavailable in this region")
    elif all(item.price_rub is None for item in in_stock_items):
        if all(item.club_price_rub is not None for item in in_stock_items):
            warnings.append("info:card_price_only: in-stock items carry only conditional club prices")
        else:
            warnings.append("no_prices_on_page: every in-stock item lacks a readable price — likely API drift")
    return warnings


def _card_warnings(parsed: dict[str, Any]) -> list[str]:
    warnings: list[str] = []
    card_only = (
        parsed["in_stock"] is not False and parsed["price_rub"] is None and parsed.get("club_price_rub") is not None
    )
    if parsed["in_stock"] is False:
        warnings.append("info:out_of_stock: product is currently unavailable in this region (price_rub is null)")
    elif parsed["price_rub"] is None:
        if card_only:
            warnings.append("info:card_price_only: product carries only a conditional club price (price_rub is null)")
        else:
            warnings.append("no_price: in-stock product carries no readable price on DOM Лента")
    offer_check = {**parsed, "price_rub": parsed["club_price_rub"]} if card_only else parsed
    warnings.extend(R.validate_offer(offer_check, require_title=True))
    return warnings


def _cacheable_search(payload: Any, limit: int, *, page: int = 1) -> bool:
    try:
        parsed = parser.parse_search_payload(payload)
        total = parsed["total_available"]
        if page == 1 and not parsed["items"] and total is not None and total > 0:
            return False
        items = [_to_product(row) for row in parsed["items"][:limit]]
        return not R.health_warnings(_search_warnings(payload, items, ""))
    except Exception:
        return False


def _cacheable_card(payload: Any, requested_id: str) -> bool:
    try:
        parsed = parser.parse_card_payload(payload, requested_id=requested_id)
        if parsed.get("status") != "ok":
            return False
        return not R.health_warnings(_card_warnings(parsed))
    except Exception:
        return False


async def _fetch_offers_json(
    request_body: dict[str, Any],
    cache_key: str,
    label: str,
    *,
    use_cache: bool,
    cache_if: Any,
) -> tuple[Any, bool]:
    if use_cache:
        cached = _cache.get(cache_key)
        if cached is not None:
            return cached, True

    async def fetch() -> Any:
        active = host_cooldowns().active_for_hosts(parser.PAGE_HOSTS, source="domlenta")
        if active is not None:
            raise_tool_error(RateLimitedError("domlenta", retry_after_s=active.remaining_s))
        log_event(f"{label}.http", endpoint=OFFERS_SEARCH_URL, level=logging.DEBUG, logger_name=__name__)
        client = build_client(timeout_s=_settings.timeout, headers=HEADERS, proxy=_proxy())
        async with client:
            try:
                status, text, retry_after = await _post_json_with_retries(
                    client,
                    OFFERS_SEARCH_URL,
                    payload=request_body,
                    max_bytes=_settings.max_body_bytes,
                    retries=_settings.net_retries,
                    backoff_s=_settings.net_backoff_s,
                )
            except (httpx.TransportError, BodyTooLargeError) as exc:
                _raise_transport_exception(exc, label)
                raise AssertionError("unreachable") from exc  # pragma: no cover
        return _classify_and_decode(status, text, retry_after, label)

    if not use_cache:
        return await fetch(), False

    data = await _cache.get_or_fetch(cache_key, fetch, cache_if=cache_if)
    return data, False


# END_BLOCK_VALIDATED_CACHE


# START_BLOCK_TOOLS
async def _run_search(
    query: str,
    *,
    page: int,
    limit: int,
    sort: SortOption,
    region_id: int,
    use_cache: bool,
) -> DomlentaSearchResponse:
    text = (query or "").strip()
    if len(text) < 2:
        raise_tool_error(BadRequestError("query must be at least 2 non-space characters"))
    if sort not in _SORT_VALUES:
        raise_tool_error(BadRequestError(f"invalid sort {sort!r}: expected relevance, price_asc, popular, or name"))

    offset = (page - 1) * limit
    request_body: dict[str, Any] = {
        "device_id": _DEVICE_ID,
        "filter": {"region_id": region_id, "query": text},
        "include": ["images", "store_offers", "brand"],
        "pagination": {"limit": limit, "offset": offset},
    }
    if sort != "relevance":
        request_body["sort"] = _SORT_VALUES[sort]

    cache_key = f"search:{region_id}:{text.lower()}:{sort}:{page}:{limit}"
    log_event("domlenta_search.start", query=text[:60], page=page, limit=limit, sort=sort, region_id=region_id)
    try:
        payload, cached = await _fetch_offers_json(
            request_body,
            cache_key,
            "domlenta_search",
            use_cache=use_cache,
            cache_if=lambda data: _cacheable_search(data, limit, page=page),
        )
        try:
            parsed = parser.parse_search_payload(payload)
        except ValueError as exc:
            if use_cache:
                _cache.invalidate(cache_key)
            raise_tool_error(ParserDriftError(f"domlenta_search: {exc}", provider="domlenta"))
            raise AssertionError("unreachable") from exc  # pragma: no cover

        total = parsed["total_available"]
        if page == 1 and not parsed["items"] and total is not None and total > 0:
            if use_cache:
                _cache.invalidate(cache_key)
            raise_tool_error(
                ParserDriftError(
                    f"domlenta_search: page 1 returned 0 items while upstream reported total={total}",
                    provider="domlenta",
                )
            )
        if not cached:
            _record_success()

        items = [_to_product(row) for row in parsed["items"][:limit]]
        warnings = _search_warnings(payload, items, text)
        has_next = bool(items) and total is not None and (offset + len(items)) < total
        healthy = not R.health_warnings(warnings)
        log_event("domlenta_search.done", query=text[:60], returned=len(items), total=total, cached=cached)
        return DomlentaSearchResponse(
            query=text,
            region_id=region_id,
            sort=sort,
            page=page,
            total_available=total,
            has_next_page=has_next,
            returned=len(items),
            items=items,
            meta=MetaOut(
                source="domlenta_search",
                healthy=healthy,
                warnings=R.bound_warnings(warnings),
                cached=cached,
            ),
        )
    except ToolError:
        raise
    except Exception as exc:
        log_event("domlenta_search.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"domlenta_search failed: {exc}"), provider="domlenta")


async def _run_card(product_id_or_url: str, *, region_id: int, use_cache: bool) -> DomlentaCardResponse:
    pid = parser.extract_product_id(product_id_or_url)
    if not pid:
        raise_tool_error(
            BadRequestError(
                f"invalid product_id_or_url {product_id_or_url!r}: expected numeric DOM Лента product_id or "
                "https://new.domlenta.ru/product/<slug>-<id>/<offer_id>/ URL"
            )
        )

    request_body = {
        "device_id": _DEVICE_ID,
        "filter": {"region_id": region_id, "product_id": [int(pid)]},
        "include": ["images", "store_offers", "brand"],
        "pagination": {"limit": 1, "offset": 0},
    }
    cache_key = f"card:{region_id}:{pid}"
    log_event("domlenta_card.start", product_id=pid, region_id=region_id)
    try:
        payload, cached = await _fetch_offers_json(
            request_body,
            cache_key,
            "domlenta_card",
            use_cache=use_cache,
            cache_if=lambda data: _cacheable_card(data, pid),
        )
        try:
            parsed = parser.parse_card_payload(payload, requested_id=pid)
        except ValueError as exc:
            if use_cache:
                _cache.invalidate(cache_key)
            raise_tool_error(ParserDriftError(f"domlenta_card: {exc}", provider="domlenta"))
            raise AssertionError("unreachable") from exc  # pragma: no cover
        if not cached:
            _record_success()

        if parsed["status"] == "not_found":
            if use_cache:
                _cache.invalidate(cache_key)
            raise_tool_error(NotFoundError(f"domlenta_card: product {pid} not found", provider="domlenta"))

        warnings = _card_warnings(parsed)
        healthy = not R.health_warnings(warnings)
        log_event(
            "domlenta_card.done", product_id=pid, price=parsed["price_rub"], in_stock=parsed["in_stock"], cached=cached
        )
        return DomlentaCardResponse(
            product_id=parsed["product_id"],
            offer_id=parsed["offer_id"],
            vendor_code=parsed["vendor_code"],
            barcode=parsed["barcode"],
            title=parsed["title"],
            brand=parsed["brand"],
            price_rub=parsed["price_rub"],
            price_unit=parsed["price_unit"],
            old_price_rub=parsed["old_price_rub"],
            discount_percent=parsed["discount_percent"],
            secondary_price_rub=parsed["secondary_price_rub"],
            secondary_price_unit=parsed["secondary_price_unit"],
            club_price_rub=parsed["club_price_rub"],
            in_stock=parsed["in_stock"],
            stock_qty=parsed["stock_qty"],
            stores_in_stock=parsed["stores_in_stock"],
            weight_kg=parsed["weight_kg"],
            dimensions_mm=parsed["dimensions_mm"],
            category_path=parsed["category_path"],
            description=parsed["description"],
            url=parsed["url"],
            image=parsed["image"],
            region_id=region_id,
            meta=MetaOut(
                source="domlenta_card",
                healthy=healthy,
                warnings=R.bound_warnings(warnings),
                cached=cached,
            ),
        )
    except ToolError:
        raise
    except Exception as exc:
        log_event("domlenta_card.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"domlenta_card failed: {exc}"), provider="domlenta")


@mcp.tool(
    name="domlenta_search",
    title="DOM Лента (ex-OBI) DIY Search",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def domlenta_search(
    query: Annotated[
        str,
        Field(
            min_length=2, max_length=200, description="DIY or home-improvement query, e.g. 'шуруповерт' or 'ламинат'."
        ),
    ],
    page: Annotated[int, Field(default=1, ge=1, le=30, description="1-based page number.")] = 1,
    limit: Annotated[int, Field(default=12, ge=1, le=48, description="Maximum items to request for this page.")] = 12,
    sort: Annotated[
        SortOption,
        Field(default="relevance", description="Sort order: 'relevance' (default), 'price_asc', 'popular', or 'name'."),
    ] = "relevance",
    region_id: Annotated[
        int,
        Field(default=1, ge=1, le=1000, description="DOM Лента region id (1 = Moscow, default)."),
    ] = 1,
    ctx: Context | None = None,
) -> DomlentaSearchResponse:
    """Search DOM Лента / ex-OBI (new.domlenta.ru) DIY and home-improvement catalog via its public JSON API.

    Returns products with everyday ruble price_rub, selling unit (price_unit: 'шт.', 'уп.', 'м²'),
    optional struck-through old_price_rub and secondary unit price, stock quantities across regional
    stores, and category path. Missing or out-of-stock prices are None — never 0; cashback amounts
    are never quoted as prices. Zero matches returns healthy=True with an info:no_results note.

    Full field list and error codes: `guide://domlenta/domlenta_search`.
    """
    _ = ctx
    return await _run_search(query, page=page, limit=limit, sort=sort, region_id=region_id, use_cache=True)


@mcp.tool(
    name="domlenta_card",
    title="DOM Лента (ex-OBI) Product Card",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def domlenta_card(
    product_id_or_url: Annotated[
        str,
        Field(
            min_length=1,
            max_length=400,
            description="Numeric DOM Лента product_id (e.g. '5859') or https://new.domlenta.ru/product/...-<id>/<offer>/ URL.",
        ),
    ],
    region_id: Annotated[
        int,
        Field(default=1, ge=1, le=1000, description="DOM Лента region id (1 = Moscow, default)."),
    ] = 1,
    ctx: Context | None = None,
) -> DomlentaCardResponse:
    """Fetch full offer detail from DOM Лента / ex-OBI (new.domlenta.ru) by product_id or URL.

    Foreign hosts, non-standard ports, and malformed URLs are rejected before any request is sent.
    price_rub is None when out of stock or absent — never 0; old_price_rub and discount_percent are
    cleared when unavailable. Product titles and descriptions are untrusted catalog text.

    Full field list and error codes: `guide://domlenta/domlenta_card`.
    """
    _ = ctx
    return await _run_card(product_id_or_url, region_id=region_id, use_cache=True)


# END_BLOCK_TOOLS


# START_BLOCK_SELFCHECK
async def domlenta_selfcheck(ctx: Context | None = None) -> DomlentaSelfcheckResponse:
    """Probe DOM Лента search and chained card directly (bypassing cache) and return a tri-state verdict."""
    _ = ctx
    log_event("domlenta_selfcheck.start")
    checks: dict[str, DomlentaSelfcheckEntry] = {}
    probe_id: str | None = None

    try:
        search = await _run_search(
            _settings.selfcheck_query,
            page=1,
            limit=5,
            sort="relevance",
            region_id=_settings.region_id,
            use_cache=False,
        )
        priced = [item for item in search.items if item.price_rub is not None]
        reason = R.price_gate(len(search.items), len(priced))
        healthy = bool(search.items) and bool(priced) and search.meta.healthy
        notes: list[str] = []
        if not healthy:
            if not search.items or not priced:
                notes.append("search parsed but produced no priced items")
            else:
                notes.extend(R.health_warnings(search.meta.warnings) or ["search reported unhealthy metadata"])
        checks["search"] = DomlentaSelfcheckEntry.model_validate(
            {
                "state": "healthy" if healthy else "drift",
                "detail": f"returned={search.returned} total={search.total_available} priced={len(priced)}",
                "notes": notes,
                "reason": reason,
                "priced": len(priced),
            }
        )
        for item in priced or search.items:
            if item.product_id:
                probe_id = item.product_id
                break
    except Exception as exc:
        err_entry = R.selfcheck_error_entry(exc, baseline=f"search:{_settings.selfcheck_query}")
        checks["search"] = DomlentaSelfcheckEntry.model_validate({**err_entry, "detail": _redact(str(exc))[:200]})

    if probe_id:
        try:
            card = await _run_card(probe_id, region_id=_settings.region_id, use_cache=False)
            healthy = bool(card.title) and (card.price_rub is not None or card.in_stock is False) and card.meta.healthy
            notes = [] if healthy else (R.health_warnings(card.meta.warnings) or ["card missing title or price"])
            checks["card"] = DomlentaSelfcheckEntry(
                state="healthy" if healthy else "drift",
                detail=f"id={card.product_id} title={card.title[:35]!r} price={card.price_rub} unit={card.price_unit!r}",
                notes=notes,
            )
        except Exception as exc:
            err_entry = R.selfcheck_error_entry(exc, baseline=f"card:{probe_id}")
            checks["card"] = DomlentaSelfcheckEntry.model_validate({**err_entry, "detail": _redact(str(exc))[:200]})
    else:
        checks["card"] = DomlentaSelfcheckEntry.model_validate(
            {
                "state": "inconclusive",
                "detail": "skipped: search returned no product_id to probe",
                "notes": ["card probe depends on a live id from search"],
                "reason": "skipped",
            }
        )

    states = {entry.state for entry in checks.values()}
    status = "drift_detected" if "drift" in states else ("success" if states == {"healthy"} else "inconclusive")
    try:
        tool_count = len(await mcp.list_tools())
    except Exception:
        tool_count = 0

    log_event("domlenta_selfcheck.done", status=status, checks=len(checks))
    return DomlentaSelfcheckResponse(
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
