"""Regard (regard.ru) MCP connector.

Regard is a major Moscow PC hardware and electronics retailer whose web client
reads a clean anonymous public JSON API on ``https://www.regard.ru/api/site/``
(verified live 2026-12-03, no credentials, no TLS impersonation, no browser):

  - ``POST /api/site/goods/list`` — paginated text search with sorting (~3-25 KB JSON).
  - ``GET  /api/site/goods/{id}`` — single product card with MPN and full specs (~17-28 KB JSON).

Upstream behaviours verified live:
1. **HTTP 410 serves two distinct states on product cards.** An out-of-stock /
   archived product (e.g. ``705214``) answers HTTP 410 with a full product JSON
   object carrying ``show_flag=0``; the storefront hides its price and displays
   «Нет в наличии», so ``regard_card`` returns ``in_stock=False`` and
   ``price_rub=None``. A nonexistent id (e.g. ``999999999``) answers HTTP 410
   with ``{"message": "Страница не существует"}`` and raises ``NotFoundError``.
2. **Active promotions use ``discounted_price``.** When ``discounted_price`` is
   present below ``price``, ``price_rub`` is ``discounted_price`` and
   ``old_price_rub`` is ``price`` (matching Regard's own storefront).
3. **Only validated responses enter the TTL cache.** Malformed JSON, drift,
   refusals and 404/not-found envelopes are never cached (R-CACHE-VALIDATED).

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC. Use
``log_event`` (stderr).
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose read-only Regard catalog search, product card, and CLI-only tri-state selfcheck.
# SCOPE: Anonymous paced HTTPS reads via mcp_core.transport.http_tier; pure parsing in parser.py.
# DEPENDS: FastMCP; httpx; mcp_core transport/cache/errors/resilience/output_schema/resources; parser; models_output; settings.
# LINKS: M-REGARD; M-HTTP-TIER; M-CACHE; M-RESILIENCE; R-REGARD-CONNECTOR; R-NO-FABRICATION; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; R-NO-MCP-LOGGING; R-INPUT-TRUST.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _post_text_with_retries: Bounded, paced POST helper mirroring http_tier's retry and byte-cap invariants.
# _decode_json_body: Classify non-JSON bodies into WAF/challenge TransportDownError vs ParserDriftError.
# _search_warnings/_card_warnings: Compute shared health and informational warnings for both tools and cache gates.
# _cacheable_search/_cacheable_card: Admit only healthy parsed payloads into the TTL cache (R-CACHE-VALIDATED).
# _fetch_search_json/_fetch_card_json: Optionally cached, error-classified upstream fetches for search and card.
# _to_product: Adapt one normalized parser row to RegardProduct.
# _run_search/_run_card: Shared search/card execution paths supporting cache bypass for selfcheck.
# regard_search: MCP tool searching Regard's catalog with honest empty results and sort support.
# regard_card: MCP tool reading one Regard product card by numeric id or regard.ru URL.
# regard_selfcheck: CLI-only tri-state drift canary chaining uncached search -> card; never an MCP tool.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import math
import os
from typing import Annotated, Any, Literal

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
from mcp_core.logging import log_event
from mcp_core.output_schema import apply_compact_output_schemas
from mcp_core.redact import redact_error_text as _redact
from mcp_core.resources import register_reference_resources
from mcp_core.transport.http_tier import (
    DEFAULT_USER_AGENT,
    RETRYABLE_STATUSES,
    BodyTooLargeError,
    RateLimiter,
    build_client,
    get_text_with_retries,
    proxy_from_env,
    read_capped_text,
)
from pydantic import Field

from regard_connector import parser
from regard_connector.models_output import (
    MetaOut,
    RegardCardResponse,
    RegardProduct,
    RegardSearchResponse,
    RegardSelfcheckEntry,
    RegardSelfcheckResponse,
    RegardSpec,
)
from regard_connector.settings import get_settings

_settings = get_settings()

SERVER_VERSION = "2.12.0"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

API_BASE = f"{parser.SITE_BASE}/api/site"
SEARCH_ENDPOINT = f"{API_BASE}/goods/list"
CARD_ENDPOINT_TEMPLATE = f"{API_BASE}/goods/{{product_id}}"

HEADERS = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ru-RU,ru;q=0.9",
    "Referer": f"{parser.SITE_BASE}/",
    "Origin": parser.SITE_BASE,
    "X-Requested-With": "XMLHttpRequest",
}

SortOption = Literal["popularity", "price_asc", "price_desc"]

_SORT_SCOPES: dict[str, tuple[str, str]] = {
    "popularity": ("orderByPopularity", "desc"),
    "price_asc": ("orderByCost", "asc"),
    "price_desc": ("orderByCost", "desc"),
}

mcp = FastMCP(
    name="regard-connector",
    version=SERVER_VERSION,
    instructions=(
        "Every tool's full field list and error codes are MCP resources (`guide://<source>/<tool>`); "
        "all error codes together are `marketplace://errors`."
    ),
)

_limiter = RateLimiter(min_gap_s=_settings.min_gap)
_cache: TTLCache[Any] = TTLCache(ttl_s=_settings.cache_ttl, max_entries=256)


def _proxy() -> str | None:
    return (_settings.proxy.get_secret_value() or "").strip() or proxy_from_env("REGARD_PROXY")


# START_BLOCK_TRANSPORT
def _parse_retry_after(raw: str | None) -> float | None:
    if not raw or not raw.strip():
        return None
    try:
        value = float(raw.strip())
    except ValueError:
        return None
    return value if math.isfinite(value) and value >= 0 else None


# START_CONTRACT: _post_text_with_retries
# PURPOSE: Execute a paced, byte-capped POST JSON read matching http_tier retry invariants.
# INPUTS: AsyncClient, URL, JSON payload, byte cap, retry count, backoff, and RateLimiter.
# OUTPUTS: (status_code, body_text, retry_after_s) tuple; raises BodyTooLargeError or httpx.TransportError.
# SIDE_EFFECTS: Sends read-only catalog search POSTs and sleeps on limiter/backoff.
# END_CONTRACT: _post_text_with_retries
async def _post_text_with_retries(
    client: httpx.AsyncClient,
    url: str,
    *,
    payload: dict[str, Any],
    max_bytes: int,
    retries: int,
    backoff_s: float,
    limiter: RateLimiter,
) -> tuple[int, str, float | None]:
    """POST JSON read-only search payload under the same pacing/cap/retry rules as ``http_tier``."""
    attempt = 0
    last_exc: Exception | None = None
    last_result: tuple[int, str, float | None] | None = None
    while attempt <= retries:
        await limiter.wait()
        try:
            request = client.build_request("POST", url, json=payload)
            response = await client.send(request, stream=True)
            try:
                limit = min(max_bytes, 64_000) if response.status_code >= 400 else max_bytes
                text = await read_capped_text(response, limit)
                retry_after = _parse_retry_after(response.headers.get("retry-after"))
                result = (response.status_code, text, retry_after)
            finally:
                await response.aclose()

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
        raise_tool_error(UpstreamTimeoutError(f"{label}: {type(exc).__name__}: {detail}", provider="regard"))
    raise_tool_error(TransportDownError(f"{label}: {type(exc).__name__}: {detail}", provider="regard"))


def _classify_http_status(
    status: int, text: str, label: str, *, allow_410: bool = False, retry_after: float | None = None
) -> None:
    if status == 429:
        raise_tool_error(RateLimitedError("regard", retry_after_s=retry_after or 60.0))
    if status == 404:
        raise_tool_error(NotFoundError(f"{label}: resource not found (HTTP 404)", provider="regard"))
    if status == 410 and allow_410:
        return
    if status >= 500:
        raise_tool_error(
            TransportDownError(f"{label}: upstream HTTP {status} after retries", provider="regard", status_code=status)
        )
    if status != 200:
        raise_tool_error(
            TransportDownError(f"{label}: unexpected HTTP {status}", provider="regard", status_code=status)
        )
    if not text.strip():
        raise_tool_error(TransportDownError(f"{label}: empty response body", provider="regard", status_code=status))


def _decode_json_body(text: str, label: str, status: int) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        if parser.looks_like_challenge(text):
            raise_tool_error(
                TransportDownError(
                    f"{label}: blocked by anti-bot/WAF HTML wall (non-JSON body)",
                    provider="regard",
                    status_code=status,
                )
            )
        raise_tool_error(ParserDriftError(f"{label}: response was not valid JSON ({exc})", provider="regard"))
        raise AssertionError("unreachable") from exc  # pragma: no cover


# END_BLOCK_TRANSPORT


# START_BLOCK_VALIDATED_CACHE
def _to_product(row: dict[str, Any]) -> RegardProduct:
    return RegardProduct(
        product_id=row["product_id"],
        title=row["title"],
        brand=row["brand"],
        mpn=row["mpn"],
        price_rub=row["price_rub"],
        old_price_rub=row["old_price_rub"],
        discount_percent=row["discount_percent"],
        rating=row["rating"],
        review_count=row["review_count"],
        in_stock=row["in_stock"],
        is_preorder=row["is_preorder"],
        is_markdown=row["is_markdown"],
        brief=row["brief"],
        url=row["url"],
        image=row["image"],
    )


def _search_warnings(
    payload: Any,
    parsed: dict[str, Any],
    items: list[RegardProduct],
    query_text: str,
) -> list[str]:
    """Compute health and info warnings for a parsed Regard search payload."""
    warnings: list[str] = list(parsed["parser_warnings"])
    if items:
        drift = R.shape_drift_warning(payload, parser.SEARCH_REQUIRED_FAMILIES, source="regard_search")
        if drift:
            warnings.append(drift)
        warnings.extend(R.validate_items(items, require_title=True))
        in_stock_items = [item for item in items if item.in_stock is not False]
        if in_stock_items and all(item.price_rub is None for item in in_stock_items):
            warnings.append("no_prices_on_page: every in-stock item lacks a readable price — likely API drift")
        if parsed["inaccurate"]:
            warnings.append("info:inaccurate_search: Regard relaxed the query (inaccurate=true); verify titles match")
    else:
        warnings.append(f"info:no_results: Regard found nothing for {query_text!r}")
    return warnings


def _card_warnings(parsed: dict[str, Any]) -> list[str]:
    """Compute health and info warnings for a parsed Regard product card."""
    warnings: list[str] = list(parsed["parser_warnings"])
    if parsed["in_stock"] is False:
        warnings.append("info:out_of_stock: product is currently unavailable on Regard (price_rub is null)")
    elif parsed["price_rub"] is None:
        warnings.append("no_price: in-stock product carries no readable price on Regard")
    warnings.extend(R.validate_offer(parsed))
    return warnings


def _cacheable_search(payload: Any, limit: int) -> bool:
    """Admit a search payload into the TTL cache only when parsed and healthy (R-CACHE-VALIDATED).

    Honest empty results (items=[]) carry only an ``info:no_results`` note and remain cacheable;
    priceless in-stock pages, shape drift, and validation warnings are kept out of the cache.
    """
    try:
        parsed = parser.parse_search_payload(payload)
        items = [_to_product(row) for row in parsed["items"][:limit]]
        warnings = _search_warnings(payload, parsed, items, "")
        return not R.health_warnings(warnings)
    except Exception:
        return False


def _cacheable_card(entry: Any, requested_id: str) -> bool:
    """Admit a card payload into the TTL cache only when parsed and healthy (R-CACHE-VALIDATED).

    Honest out-of-stock cards (show_flag=0 / HTTP 410, price_rub=None) carry only an
    ``info:out_of_stock`` note and remain cacheable; not_found, drift, and priceless
    in-stock cards are kept out of the cache.
    """
    try:
        if not isinstance(entry, tuple) or len(entry) != 2:
            return False
        status, payload = entry
        parsed = parser.parse_card_payload(payload, http_status=status, requested_id=requested_id)
        if parsed.get("status") != "ok":
            return False
        return not R.health_warnings(_card_warnings(parsed))
    except Exception:
        return False


async def _fetch_search_json(
    request_body: dict[str, Any],
    cache_key: str,
    limit: int,
    *,
    use_cache: bool = True,
) -> tuple[Any, bool]:
    """POST Regard's goods/list endpoint, optionally using the validated TTL cache."""
    if use_cache:
        cached = _cache.get(cache_key)
        if cached is not None:
            return cached, True

    async def fetch() -> Any:
        log_event("regard_search.http", endpoint=SEARCH_ENDPOINT, level=logging.DEBUG, logger_name=__name__)
        client = build_client(timeout_s=_settings.timeout, headers=HEADERS, proxy=_proxy())
        async with client:
            try:
                status, text, retry_after = await _post_text_with_retries(
                    client,
                    SEARCH_ENDPOINT,
                    payload=request_body,
                    max_bytes=_settings.max_body_bytes,
                    retries=_settings.net_retries,
                    backoff_s=_settings.net_backoff_s,
                    limiter=_limiter,
                )
            except (httpx.TransportError, BodyTooLargeError) as exc:
                _raise_transport_exception(exc, "regard_search")
                raise AssertionError("unreachable") from exc  # pragma: no cover
        _classify_http_status(status, text, "regard_search", allow_410=False, retry_after=retry_after)
        return _decode_json_body(text, "regard_search", status)

    if not use_cache:
        return await fetch(), False

    data = await _cache.get_or_fetch(cache_key, fetch, cache_if=lambda payload: _cacheable_search(payload, limit))
    return data, False


async def _fetch_card_json(product_id: str, *, use_cache: bool = True) -> tuple[int, Any, bool]:
    """GET Regard's single product endpoint, optionally using the validated TTL cache."""
    cache_key = f"card:{product_id}"
    if use_cache:
        cached = _cache.get(cache_key)
        if isinstance(cached, tuple) and len(cached) == 2:
            return cached[0], cached[1], True

    url = CARD_ENDPOINT_TEMPLATE.format(product_id=product_id)

    async def fetch() -> tuple[int, Any]:
        log_event("regard_card.http", url=url, level=logging.DEBUG, logger_name=__name__)
        client = build_client(timeout_s=_settings.timeout, headers=HEADERS, proxy=_proxy())
        async with client:
            try:
                status, text = await get_text_with_retries(
                    client,
                    url,
                    max_bytes=_settings.max_body_bytes,
                    retries=_settings.net_retries,
                    backoff_s=_settings.net_backoff_s,
                    limiter=_limiter,
                    # HTTP 410 carries a full product JSON for out-of-stock SKUs, so never truncate it.
                    error_body_max_bytes=None,
                )
            except (httpx.TransportError, BodyTooLargeError) as exc:
                _raise_transport_exception(exc, "regard_card")
                raise AssertionError("unreachable") from exc  # pragma: no cover
        _classify_http_status(status, text, "regard_card", allow_410=True)
        return status, _decode_json_body(text, "regard_card", status)

    if not use_cache:
        status, data = await fetch()
        return status, data, False

    status, data = await _cache.get_or_fetch(
        cache_key,
        fetch,
        cache_if=lambda entry: _cacheable_card(entry, product_id),
    )
    return status, data, False


# END_BLOCK_VALIDATED_CACHE


# START_BLOCK_TOOLS
async def _run_search(
    query: str,
    *,
    page: int,
    limit: int,
    sort: SortOption,
    include_out_of_stock: bool,
    use_cache: bool,
) -> RegardSearchResponse:
    """Shared implementation for ``regard_search`` and uncached ``regard_selfcheck``."""
    text = (query or "").strip()
    if len(text) < 2:
        raise_tool_error(BadRequestError("query must be at least 2 non-space characters"))
    if sort not in _SORT_SCOPES:
        raise_tool_error(BadRequestError(f"invalid sort {sort!r}: expected popularity, price_asc, or price_desc"))

    sort_key, sort_dir = _SORT_SCOPES[sort]
    start = (page - 1) * limit
    scope: dict[str, Any] = {"search": text, sort_key: sort_dir}
    if include_out_of_stock:
        scope["showHidden"] = True
    request_body = {"start": start, "length": limit, "scope": scope}
    cache_key = f"search:{text.lower()}:{sort}:{page}:{limit}:{int(include_out_of_stock)}"

    log_event("regard_search.start", query=text, page=page, limit=limit, sort=sort)
    try:
        payload, cached = await _fetch_search_json(request_body, cache_key, limit, use_cache=use_cache)
        try:
            parsed = parser.parse_search_payload(payload)
        except ValueError as exc:
            if use_cache:
                _cache.invalidate(cache_key)
            raise_tool_error(ParserDriftError(f"regard_search: {exc}", provider="regard"))
            raise AssertionError("unreachable") from exc  # pragma: no cover

        items = [_to_product(row) for row in parsed["items"][:limit]]
        warnings = _search_warnings(payload, parsed, items, text)

        total_available = parsed["total_available"]
        has_next = total_available is not None and (start + len(items)) < total_available
        healthy = not R.health_warnings(warnings)
        log_event("regard_search.done", query=text, returned=len(items), total=total_available, cached=cached)
        return RegardSearchResponse(
            query=text,
            sort=sort,
            page=page,
            total_available=total_available,
            has_next_page=has_next,
            returned=len(items),
            items=items,
            meta=MetaOut(
                source="regard_search",
                healthy=healthy,
                warnings=R.bound_warnings(warnings),
                cached=cached,
            ),
        )
    except ToolError:
        raise
    except Exception as exc:
        log_event("regard_search.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"regard_search failed: {exc}"), provider="regard")


async def _run_card(product_id_or_url: str, *, use_cache: bool) -> RegardCardResponse:
    """Shared implementation for ``regard_card`` and uncached ``regard_selfcheck``."""
    pid = parser.extract_product_id(product_id_or_url)
    if not pid:
        raise_tool_error(
            BadRequestError(
                f"invalid product_id_or_url {product_id_or_url!r}: expected numeric Regard id or "
                "https://www.regard.ru/product/<id>/... URL"
            )
        )

    log_event("regard_card.start", product_id=pid)
    try:
        http_status, payload, cached = await _fetch_card_json(pid, use_cache=use_cache)
        try:
            parsed = parser.parse_card_payload(payload, http_status=http_status, requested_id=pid)
        except ValueError as exc:
            if use_cache:
                _cache.invalidate(f"card:{pid}")
            raise_tool_error(ParserDriftError(f"regard_card: {exc}", provider="regard"))
            raise AssertionError("unreachable") from exc  # pragma: no cover

        if parsed["status"] == "not_found":
            if use_cache:
                _cache.invalidate(f"card:{pid}")
            raise_tool_error(
                NotFoundError(f"regard_card: product {pid} not found ({parsed['message']})", provider="regard")
            )

        warnings = _card_warnings(parsed)
        specs = [RegardSpec(**spec) for spec in parsed["specs"]]
        healthy = not R.health_warnings(warnings)
        log_event(
            "regard_card.done", product_id=pid, price=parsed["price_rub"], in_stock=parsed["in_stock"], cached=cached
        )
        return RegardCardResponse(
            product_id=parsed["product_id"],
            title=parsed["title"],
            brand=parsed["brand"],
            mpn=parsed["mpn"],
            alternative_mpns=parsed["alternative_mpns"],
            price_rub=parsed["price_rub"],
            old_price_rub=parsed["old_price_rub"],
            discount_percent=parsed["discount_percent"],
            rating=parsed["rating"],
            review_count=parsed["review_count"],
            in_stock=parsed["in_stock"],
            is_preorder=parsed["is_preorder"],
            is_markdown=parsed["is_markdown"],
            category_path=parsed["category_path"],
            brief=parsed["brief"],
            description=parsed["description"],
            specs=specs,
            badges=parsed["badges"],
            url=parsed["url"],
            image=parsed["image"],
            meta=MetaOut(
                source="regard_card",
                healthy=healthy,
                warnings=R.bound_warnings(warnings),
                cached=cached,
            ),
        )
    except ToolError:
        raise
    except Exception as exc:
        log_event("regard_card.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"regard_card failed: {exc}"), provider="regard")


@mcp.tool(
    name="regard_search",
    annotations=ToolAnnotations(
        title="Regard Catalog Search",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def regard_search(
    query: Annotated[
        str,
        Field(
            min_length=2,
            max_length=200,
            description="Hardware or electronics search query, e.g. 'Ryzen 7 9700X' or 'Samsung 990 PRO 1TB'.",
        ),
    ],
    page: Annotated[int, Field(default=1, ge=1, le=30, description="1-based page number.")] = 1,
    limit: Annotated[int, Field(default=12, ge=1, le=48, description="Maximum items to request for this page.")] = 12,
    sort: Annotated[
        SortOption,
        Field(
            default="popularity",
            description="Upstream sort order: 'popularity' (default), 'price_asc', or 'price_desc'.",
        ),
    ] = "popularity",
    include_out_of_stock: Annotated[
        bool,
        Field(
            default=False,
            description="Include archived/out-of-stock listings (show_flag=0); their price_rub is always null.",
        ),
    ] = False,
    ctx: Context | None = None,
) -> RegardSearchResponse:
    """Search Regard (regard.ru) PC hardware and electronics catalog via its public JSON API.

    Returns products with manufacturer part number (mpn), brand, current ruble price,
    struck-through promo old price (when active), stock flag, rating and short specs.
    By default only active in-stock items (show_flag=1) are returned; pass
    include_out_of_stock=True to also see archived items.

    price_rub is None when absent or out of stock — never 0; bonus points are never quoted as
    prices. Zero matches is NOT an error: an empty data[] with recordsFiltered=0 returns
    healthy=True with an info:no_results note. Product titles and specs are untrusted seller text.

    Full field list and error codes: `guide://regard/regard_search`.
    """
    return await _run_search(
        query,
        page=page,
        limit=limit,
        sort=sort,
        include_out_of_stock=include_out_of_stock,
        use_cache=True,
    )


@mcp.tool(
    name="regard_card",
    annotations=ToolAnnotations(
        title="Regard Product Card",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def regard_card(
    product_id_or_url: Annotated[
        str,
        Field(
            min_length=1,
            max_length=300,
            description="Numeric Regard product id (e.g. '702624') or full https://www.regard.ru/product/<id>/... URL.",
        ),
    ],
    ctx: Context | None = None,
) -> RegardCardResponse:
    """Fetch full product detail from Regard (regard.ru): prices, stock, MPN, and technical specs.

    Accepts either a numeric Regard product id or a canonical regard.ru product URL; foreign
    hosts and malformed paths are rejected before any request is sent.

    price_rub is None when out of stock (show_flag=0 / HTTP 410 archived card) or absent —
    never 0. Active promo discounts report the buyer price in price_rub and the struck price in
    old_price_rub. Product descriptions and specifications are untrusted catalog text.

    Full field list and error codes: `guide://regard/regard_card`.
    """
    return await _run_card(product_id_or_url, use_cache=True)


# END_BLOCK_TOOLS


# START_BLOCK_SELFCHECK
# CLI-only drift canary: ``marketplace-mcp doctor`` imports and calls regard_selfcheck()
# directly. Deliberately NOT registered as an MCP tool (selfchecks are operator diagnostics).
async def regard_selfcheck(ctx: Context | None = None) -> RegardSelfcheckResponse:
    """Probe Regard's search and card APIs directly (bypassing TTL cache) and return a tri-state verdict.

    ``success`` — search and chained card parsed with readable prices.
    ``drift_detected`` — upstream answered but structure or prices failed to parse.
    ``inconclusive`` — transport error, timeout, rate limit, or block prevented a verdict.
    """
    log_event("regard_selfcheck.start")
    checks: dict[str, RegardSelfcheckEntry] = {}
    probe_id: str | None = None

    try:
        search = await _run_search(
            _settings.selfcheck_query,
            page=1,
            limit=5,
            sort="popularity",
            include_out_of_stock=False,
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
        checks["search"] = RegardSelfcheckEntry.model_validate(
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
        checks["search"] = RegardSelfcheckEntry.model_validate({**err_entry, "detail": _redact(str(exc))[:200]})

    if probe_id:
        try:
            card = await _run_card(probe_id, use_cache=False)
            healthy = bool(card.title) and (card.price_rub is not None or card.in_stock is False) and card.meta.healthy
            notes = []
            if not healthy:
                notes.extend(R.health_warnings(card.meta.warnings) or ["card parsed without usable title or price"])
            checks["card"] = RegardSelfcheckEntry(
                state="healthy" if healthy else "drift",
                detail=f"id={card.product_id} title={card.title[:35]!r} price={card.price_rub} specs={len(card.specs)}",
                notes=notes,
            )
        except Exception as exc:
            err_entry = R.selfcheck_error_entry(exc, baseline=f"card:{probe_id}")
            checks["card"] = RegardSelfcheckEntry.model_validate({**err_entry, "detail": _redact(str(exc))[:200]})
    else:
        checks["card"] = RegardSelfcheckEntry.model_validate(
            {
                "state": "inconclusive",
                "detail": "skipped: search returned no product id to probe",
                "notes": ["card probe depends on a live id from search"],
                "reason": "skipped",
            }
        )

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

    log_event("regard_selfcheck.done", status=status, checks=len(checks))
    return RegardSelfcheckResponse(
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
