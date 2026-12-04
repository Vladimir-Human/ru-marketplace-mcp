"""GGSel (ggsel.net) MCP connector.

GGSel is a Russian digital-goods marketplace exposing a clean public anonymous
JSON API on ``https://api.ggsel.com`` (verified live 2026-12-04, no credentials,
no TLS impersonation, no browser):

  - ``POST https://api.ggsel.com/elastic/goods/query`` — cursor-paginated text
    search with sorting, content-type ids, and RUB/USD/EUR pricing (~3-15 KB JSON).
  - ``GET  https://api.ggsel.com/goods/{id}?lang=ru`` — single digital product
    card with seller stats, option tiers, breadcrumbs, and availability (~5-17 KB JSON).

Data-truth invariants:
1. **Strict currency discipline:** ``price_rub`` holds genuine RUB quotes
   (``price_wmr`` / ``prices.RUB``) only; USD/EUR quotes populate ``price_native``
   + ``currency`` with ``price_rub=None``. Missing, zero, or inactive prices are
   ``None`` — never ``0``.
2. **Delivery & edition clarity:** Combines GGSel's ``content_type_id`` catalog
   with trap-first title cues so rentals, offline activations, and shared
   accounts never pose as full keys.
3. **Cooldowns & validated cache:** Active ``host_cooldowns()`` fast-fail before
   upstream I/O; HTTP 429 records a cooldown (``Retry-After`` or 30.0s default)
   without retrying; valid 200 calls ``_pacer.record_success()`` and
   ``host_cooldowns().clear(...)``. Only validated healthy payloads enter the
   TTL cache (R-CACHE-VALIDATED).

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC. Use
``log_event`` (stderr).
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose read-only GGSel digital goods search, product card, and CLI-only tri-state selfcheck.
# SCOPE: Anonymous paced HTTPS reads against api.ggsel.com with host cooldown propagation; pure parsing in parser.py.
# DEPENDS: FastMCP; httpx; mcp_core transport/cache/errors/http/pacing/resilience/output_schema/resources; parser; models_output; settings.
# LINKS: M-GGSEL; M-HTTP-TIER; M-PACING; M-CACHE; M-RESILIENCE; R-GGSEL-CONNECTOR; R-NO-FABRICATION; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; R-NO-MCP-LOGGING; R-INPUT-TRUST.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _polite_wait: Enforce pacing gap via shared Pacer and live _min_gap.
# _request_text_with_retries: Bounded, paced GET/POST with host_cooldowns fast-fail and strict no-retry on 429.
# _classify_http_status/_decode_json_body: Classify HTTP errors, WAF challenges, and JSON drift cleanly.
# _search_warnings/_card_warnings: Compute shared health and informational warnings respecting currency & OOS.
# _cacheable_search/_cacheable_card: Admit only healthy parsed payloads into the TTL cache (R-CACHE-VALIDATED).
# _fetch_search_json/_fetch_card_json: Optionally cached, cooldown-aware upstream fetches.
# _run_search/_run_card: Shared search/card execution paths supporting cache bypass for selfcheck.
# ggsel_search: MCP tool searching GGSel digital listings with sort, currency, and cursor pagination.
# ggsel_card: MCP tool reading one GGSel product card by numeric id or ggsel.net URL.
# ggsel_selfcheck: CLI-only tri-state drift canary chaining uncached search -> card; never an MCP tool.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import datetime
import json
import logging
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
from mcp_core.http import parse_retry_after
from mcp_core.kit import polite_wait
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

from ggsel_connector import parser
from ggsel_connector.models_output import (
    GgselCardResponse,
    GgselOptionGroup,
    GgselOptionVariant,
    GgselProduct,
    GgselSearchResponse,
    GgselSelfcheckEntry,
    GgselSelfcheckResponse,
    MetaOut,
)
from ggsel_connector.settings import get_settings

# START_BLOCK_RUNTIME_STATE
_settings = get_settings()

SERVER_VERSION = "2.12.0"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

API_HOST = parser.API_HOST
SEARCH_ENDPOINT = f"{parser.API_BASE}/elastic/goods/query"
CARD_ENDPOINT_TEMPLATE = f"{parser.API_BASE}/goods/{{product_id}}"
DEFAULT_429_COOLDOWN_S = 30.0

HEADERS = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
    "Referer": f"{parser.SITE_BASE}/",
    "Origin": parser.SITE_BASE,
}

SortOption = Literal["popularity", "sales", "price_asc", "price_desc", "rating"]
CurrencyOption = Literal["RUB", "USD", "EUR"]

_SORT_MAP: dict[str, str] = {
    "popularity": "sortByRec",
    "sales": "sortBySales",
    "price_asc": "sortByPriceUp",
    "price_desc": "sortByPriceDown",
    "rating": "sortByRating",
}
_ALLOWED_CURRENCIES: frozenset[str] = frozenset({"RUB", "USD", "EUR"})

mcp = FastMCP(
    name="ggsel-connector",
    version=SERVER_VERSION,
    instructions=(
        "GGSel (ggsel.net) digital-goods catalog: game keys, gifts, subscriptions, "
        "top-ups, and software via GGSel's public JSON API. Non-RUB quotes stay in "
        "price_native + currency with price_rub=None; check delivery_type before comparing "
        "prices. Every tool's full field list and error codes are MCP resources "
        "(`guide://<source>/<tool>`); all error codes together are `marketplace://errors`."
    ),
)

_min_gap = _settings.min_gap
_pacer = Pacer(_min_gap)
_cache: TTLCache[Any] = TTLCache(ttl_s=_settings.cache_ttl, max_entries=256)
# END_BLOCK_RUNTIME_STATE


def _proxy() -> str | None:
    return (_settings.proxy.get_secret_value() or "").strip() or proxy_from_env("GGSEL_PROXY")


# START_BLOCK_TRANSPORT
async def _polite_wait() -> None:
    """Space GGSel API calls out via live ``_min_gap``."""
    await polite_wait(_pacer, _min_gap)


# START_CONTRACT: _request_text_with_retries
# PURPOSE: Execute a paced, byte-capped GET or POST against api.ggsel.com with host_cooldowns fast-fail and strict no-retry on 429.
# INPUTS: AsyncClient, HTTP method, URL, optional params/json_body, byte cap, retry count, and backoff.
# OUTPUTS: (status_code, body_text, retry_after_s) tuple; raises RateLimitedError on active cooldown or BodyTooLargeError/httpx.TransportError.
# SIDE_EFFECTS: Checks/updates host_cooldowns(), paces requests via _pacer, and issues read-only catalog reads.
# END_CONTRACT: _request_text_with_retries
async def _request_text_with_retries(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    max_bytes: int,
    retries: int,
    backoff_s: float,
) -> tuple[int, str, float | None]:
    """Read-only HTTP GET/POST helper enforcing cooldowns, byte cap, and bounded gateway retries."""
    active_cd = host_cooldowns().active(API_HOST)
    if active_cd is not None:
        raise_tool_error(RateLimitedError("ggsel", retry_after_s=active_cd.remaining_s))

    attempt = 0
    last_exc: Exception | None = None
    last_result: tuple[int, str, float | None] | None = None
    while attempt <= retries:
        await _polite_wait()
        try:
            request = client.build_request(method, url, params=params, json=json_body)
            response = await client.send(request, stream=True)
            try:
                limit = min(max_bytes, 64_000) if response.status_code >= 400 else max_bytes
                text = await read_capped_text(response, limit)
                retry_after = parse_retry_after(response.headers.get("retry-after"))
                result = (response.status_code, text, retry_after)
            finally:
                await response.aclose()

            if response.status_code == 429:
                delay = retry_after if (retry_after is not None and retry_after > 0) else DEFAULT_429_COOLDOWN_S
                _pacer.record_refusal()
                host_cooldowns().record(API_HOST, delay, reason="rate_limited", status_code=429)
                return 429, text, delay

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
    raise last_exc if last_exc else RuntimeError("HTTP request failed without an exception")


def _raise_transport_exception(exc: Exception, label: str) -> None:
    detail = _redact(str(exc)).strip() or "(no message)"
    if isinstance(exc, httpx.TimeoutException):
        raise_tool_error(UpstreamTimeoutError(f"{label}: {type(exc).__name__}: {detail}", provider="ggsel"))
    raise_tool_error(TransportDownError(f"{label}: {type(exc).__name__}: {detail}", provider="ggsel"))


def _classify_http_status(status: int, text: str, label: str, *, retry_after: float | None = None) -> None:
    if status == 429:
        delay = retry_after if (retry_after is not None and retry_after > 0) else DEFAULT_429_COOLDOWN_S
        if host_cooldowns().active(API_HOST) is None:
            _pacer.record_refusal()
            host_cooldowns().record(API_HOST, delay, reason="rate_limited", status_code=429)
        raise_tool_error(RateLimitedError("ggsel", retry_after_s=delay))
    if status == 404:
        raise_tool_error(NotFoundError(f"{label}: resource not found (HTTP 404)", provider="ggsel"))
    if status in (401, 403):
        _pacer.record_refusal()
        raise_tool_error(
            TransportDownError(
                f"{label}: upstream refused request (HTTP {status})", provider="ggsel", status_code=status
            )
        )
    if status >= 500:
        _pacer.record_refusal()
        raise_tool_error(
            TransportDownError(f"{label}: upstream HTTP {status} after retries", provider="ggsel", status_code=status)
        )
    if status != 200:
        raise_tool_error(TransportDownError(f"{label}: unexpected HTTP {status}", provider="ggsel", status_code=status))
    if not text.strip():
        raise_tool_error(TransportDownError(f"{label}: empty response body", provider="ggsel", status_code=status))


def _decode_json_body(text: str, label: str, status: int) -> Any:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        if parser.looks_like_challenge(text):
            _pacer.record_refusal()
            raise_tool_error(
                TransportDownError(
                    f"{label}: blocked by anti-bot/WAF HTML wall (non-JSON body)",
                    provider="ggsel",
                    status_code=status,
                )
            )
        raise_tool_error(ParserDriftError(f"{label}: response was not valid JSON ({exc})", provider="ggsel"))
        raise AssertionError("unreachable") from exc  # pragma: no cover
    _pacer.record_success()
    host_cooldowns().clear(API_HOST)
    return data


# END_BLOCK_TRANSPORT


# START_BLOCK_VALIDATED_CACHE
def _to_product(row: dict[str, Any]) -> GgselProduct:
    return GgselProduct(
        product_id=row["product_id"],
        title=row["title"],
        price_rub=row["price_rub"],
        price_native=row["price_native"],
        currency=row["currency"],
        old_price_rub=row["old_price_rub"],
        discount_percent=row["discount_percent"],
        delivery_type=row["delivery_type"],
        content_type_id=row["content_type_id"],
        region=row["region"],
        in_stock=row["in_stock"],
        is_preorder=row["is_preorder"],
        instant_delivery=row["instant_delivery"],
        sales_count=row["sales_count"],
        unit_desc=row["unit_desc"],
        url=row["url"],
        image=row["image"],
    )


def _item_has_price(item: GgselProduct) -> bool:
    return item.price_rub is not None or item.price_native is not None


def _search_warnings(
    payload: Any,
    parsed: dict[str, Any],
    items: list[GgselProduct],
    query_text: str,
) -> list[str]:
    """Compute health and info warnings for a parsed GGSel search payload."""
    warnings: list[str] = list(parsed["parser_warnings"])
    if items:
        drift = R.shape_drift_warning(payload, parser.SEARCH_REQUIRED_FAMILIES, source="ggsel_search")
        if drift:
            warnings.append(drift)
        rub_items = [it for it in items if it.currency in (None, "RUB")]
        native_items = [it for it in items if it.currency not in (None, "RUB")]
        if rub_items:
            warnings.extend(R.validate_items(rub_items, require_title=True))
        if native_items:
            warnings.extend(R.validate_items(native_items, require_title=True, price_key="price_native"))
        in_stock_items = [it for it in items if it.in_stock is not False]
        if not in_stock_items:
            warnings.append("info:all_out_of_stock: every matching item is currently inactive/unavailable")
        elif all(not _item_has_price(it) for it in in_stock_items):
            warnings.append("no_prices_on_page: every active item lacks a readable price — likely API drift")
    else:
        warnings.append(f"info:no_results: GGSel found nothing for {query_text!r}")
    return warnings


def _card_warnings(parsed: dict[str, Any]) -> list[str]:
    """Compute health and info warnings for a parsed GGSel product card."""
    warnings: list[str] = list(parsed["parser_warnings"])
    has_price = parsed["price_rub"] is not None or parsed["price_native"] is not None
    if parsed["in_stock"] is False:
        warnings.append("info:out_of_stock: product is currently inactive on GGSel (price is null)")
    elif not has_price:
        warnings.append("no_price: active product carries no readable price on GGSel")
    price_key = "price_native" if parsed.get("currency") not in (None, "RUB") else None
    warnings.extend(R.validate_offer(parsed, require_title=True, price_key=price_key))
    return warnings


def _cacheable_search(payload: Any, limit: int, currency: str) -> bool:
    """Admit a search payload into the TTL cache only when parsed and healthy (R-CACHE-VALIDATED)."""
    try:
        parsed = parser.parse_search_payload(payload, requested_currency=currency)
        items = [_to_product(row) for row in parsed["items"][:limit]]
        warnings = _search_warnings(payload, parsed, items, "")
        return not R.health_warnings(warnings)
    except Exception:
        return False


def _cacheable_card(payload: Any, requested_id: str, currency: str) -> bool:
    """Admit a card payload into the TTL cache only when parsed and healthy (R-CACHE-VALIDATED)."""
    try:
        parsed = parser.parse_card_payload(payload, requested_id=requested_id, requested_currency=currency)
        if parsed.get("status") != "ok":
            return False
        return not R.health_warnings(_card_warnings(parsed))
    except Exception:
        return False


async def _fetch_search_json(
    request_body: dict[str, Any],
    cache_key: str,
    limit: int,
    currency: str,
    *,
    use_cache: bool = True,
) -> tuple[Any, bool]:
    """POST GGSel's elastic/goods/query endpoint, optionally using the validated TTL cache."""
    if use_cache:
        cached = _cache.get(cache_key)
        if cached is not None:
            return cached, True

    async def fetch() -> Any:
        log_event("ggsel_search.http", endpoint=SEARCH_ENDPOINT, level=logging.DEBUG, logger_name=__name__)
        client = build_client(timeout_s=_settings.timeout, headers=HEADERS, proxy=_proxy())
        async with client:
            try:
                status, text, retry_after = await _request_text_with_retries(
                    client,
                    "POST",
                    SEARCH_ENDPOINT,
                    json_body=request_body,
                    max_bytes=_settings.max_body_bytes,
                    retries=_settings.net_retries,
                    backoff_s=_settings.net_backoff_s,
                )
            except ToolError:
                raise
            except (httpx.TransportError, BodyTooLargeError) as exc:
                _raise_transport_exception(exc, "ggsel_search")
                raise AssertionError("unreachable") from exc  # pragma: no cover
        _classify_http_status(status, text, "ggsel_search", retry_after=retry_after)
        return _decode_json_body(text, "ggsel_search", status)

    if not use_cache:
        return await fetch(), False

    data = await _cache.get_or_fetch(
        cache_key,
        fetch,
        cache_if=lambda payload: _cacheable_search(payload, limit, currency),
    )
    return data, False


async def _fetch_card_json(product_id: str, currency: str, *, use_cache: bool = True) -> tuple[Any, bool]:
    """GET GGSel's single product endpoint, optionally using the validated TTL cache."""
    cache_key = f"card:{product_id}:{currency}"
    if use_cache:
        cached = _cache.get(cache_key)
        if cached is not None:
            return cached, True

    url = CARD_ENDPOINT_TEMPLATE.format(product_id=product_id)

    async def fetch() -> Any:
        log_event("ggsel_card.http", url=url, level=logging.DEBUG, logger_name=__name__)
        client = build_client(timeout_s=_settings.timeout, headers=HEADERS, proxy=_proxy())
        async with client:
            try:
                status, text, retry_after = await _request_text_with_retries(
                    client,
                    "GET",
                    url,
                    params={"lang": "ru"},
                    max_bytes=_settings.max_body_bytes,
                    retries=_settings.net_retries,
                    backoff_s=_settings.net_backoff_s,
                )
            except ToolError:
                raise
            except (httpx.TransportError, BodyTooLargeError) as exc:
                _raise_transport_exception(exc, "ggsel_card")
                raise AssertionError("unreachable") from exc  # pragma: no cover
        _classify_http_status(status, text, "ggsel_card", retry_after=retry_after)
        return _decode_json_body(text, "ggsel_card", status)

    if not use_cache:
        return await fetch(), False

    data = await _cache.get_or_fetch(
        cache_key,
        fetch,
        cache_if=lambda payload: _cacheable_card(payload, product_id, currency),
    )
    return data, False


# END_BLOCK_VALIDATED_CACHE


# START_BLOCK_TOOLS
async def _run_search(
    query: str,
    *,
    limit: int,
    sort: SortOption,
    currency: CurrencyOption,
    cursor: str | None,
    use_cache: bool,
) -> GgselSearchResponse:
    """Shared implementation for ``ggsel_search`` and uncached ``ggsel_selfcheck``."""
    text = (query or "").strip()
    if len(text) < 2:
        raise_tool_error(BadRequestError("query must be at least 2 non-space characters"))
    if sort not in _SORT_MAP:
        raise_tool_error(
            BadRequestError(f"invalid sort {sort!r}: expected popularity, sales, price_asc, price_desc, or rating")
        )
    cur = (currency or "RUB").strip().upper()
    if cur not in _ALLOWED_CURRENCIES:
        raise_tool_error(BadRequestError(f"invalid currency {currency!r}: expected RUB, USD, or EUR"))

    try:
        search_after = parser.parse_cursor(cursor)
    except ValueError as exc:
        raise_tool_error(BadRequestError(f"invalid cursor: {exc}"))
        raise AssertionError("unreachable") from exc  # pragma: no cover

    request_body: dict[str, Any] = {
        "search_term": text,
        "limit": limit,
        "is_preorders": False,
        "with_filters": False,
        "with_categories": False,
        "sort": _SORT_MAP[sort],
        "content_type_ids": [],
        "currency": cur,
        "lang": "ru",
        "platforms": [],
    }
    if search_after is not None:
        request_body["search_after"] = search_after

    cache_key = f"search:{text.lower()}:{cur}:{sort}:{limit}:{cursor or ''}"
    log_event("ggsel_search.start", query=text, currency=cur, limit=limit, sort=sort)
    try:
        payload, cached = await _fetch_search_json(request_body, cache_key, limit, cur, use_cache=use_cache)
        try:
            parsed = parser.parse_search_payload(payload, requested_currency=cur)
        except ValueError as exc:
            if use_cache:
                _cache.invalidate(cache_key)
            raise_tool_error(ParserDriftError(f"ggsel_search: {exc}", provider="ggsel"))
            raise AssertionError("unreachable") from exc  # pragma: no cover

        items = [_to_product(row) for row in parsed["items"][:limit]]
        warnings = _search_warnings(payload, parsed, items, text)
        total_available = parsed["total_available"]
        next_cursor = parsed["next_cursor"]
        has_next = bool(next_cursor) and (
            (total_available is not None and len(items) >= limit and total_available > len(items))
            or (total_available is None and len(items) >= limit)
        )
        healthy = not R.health_warnings(warnings)
        log_event("ggsel_search.done", query=text, returned=len(items), total=total_available, cached=cached)
        return GgselSearchResponse(
            query=text,
            currency=cur,
            sort=sort,
            total_available=total_available,
            has_next_page=has_next,
            next_cursor=next_cursor if has_next else None,
            returned=len(items),
            items=items,
            meta=MetaOut(
                source="ggsel_search",
                healthy=healthy,
                warnings=R.bound_warnings(warnings),
                cached=cached,
            ),
        )
    except ToolError:
        raise
    except Exception as exc:
        log_event("ggsel_search.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"ggsel_search failed: {exc}"), provider="ggsel")


async def _run_card(product_id_or_url: str, *, currency: CurrencyOption, use_cache: bool) -> GgselCardResponse:
    """Shared implementation for ``ggsel_card`` and uncached ``ggsel_selfcheck``."""
    pid = parser.extract_product_id(product_id_or_url)
    if not pid:
        raise_tool_error(
            BadRequestError(
                f"invalid product_id_or_url {product_id_or_url!r}: expected numeric GGSel product id or "
                "https://ggsel.net/catalog/product/...-<id> URL"
            )
        )
    cur = (currency or "RUB").strip().upper()
    if cur not in _ALLOWED_CURRENCIES:
        raise_tool_error(BadRequestError(f"invalid currency {currency!r}: expected RUB, USD, or EUR"))

    log_event("ggsel_card.start", product_id=pid, currency=cur)
    try:
        payload, cached = await _fetch_card_json(pid, cur, use_cache=use_cache)
        try:
            parsed = parser.parse_card_payload(payload, requested_id=pid, requested_currency=cur)
        except ValueError as exc:
            if use_cache:
                _cache.invalidate(f"card:{pid}:{cur}")
            raise_tool_error(ParserDriftError(f"ggsel_card: {exc}", provider="ggsel"))
            raise AssertionError("unreachable") from exc  # pragma: no cover

        if parsed["status"] == "not_found":
            if use_cache:
                _cache.invalidate(f"card:{pid}:{cur}")
            raise_tool_error(
                NotFoundError(f"ggsel_card: product {pid} not found ({parsed['message']})", provider="ggsel")
            )

        warnings = _card_warnings(parsed)
        healthy = not R.health_warnings(warnings)
        options = [
            GgselOptionGroup(
                label=g["label"],
                option_type=g["option_type"],
                required=g["required"],
                variants=[GgselOptionVariant(**v) for v in g["variants"]],
            )
            for g in parsed["edition_options"]
        ]
        log_event(
            "ggsel_card.done",
            product_id=pid,
            price_rub=parsed["price_rub"],
            price_native=parsed["price_native"],
            currency=parsed["currency"],
            in_stock=parsed["in_stock"],
            cached=cached,
        )
        return GgselCardResponse(
            product_id=parsed["product_id"],
            title=parsed["title"],
            price_rub=parsed["price_rub"],
            price_native=parsed["price_native"],
            currency=parsed["currency"],
            old_price_rub=parsed["old_price_rub"],
            discount_percent=parsed["discount_percent"],
            delivery_type=parsed["delivery_type"],
            content_type_id=parsed["content_type_id"],
            region=parsed["region"],
            in_stock=parsed["in_stock"],
            is_preorder=parsed["is_preorder"],
            instant_delivery=parsed["instant_delivery"],
            rating=parsed["rating"],
            sales_count=parsed["sales_count"],
            good_feedback=parsed["good_feedback"],
            bad_feedback=parsed["bad_feedback"],
            seller_name=parsed["seller_name"],
            seller_id=parsed["seller_id"],
            seller_rating=parsed["seller_rating"],
            category_path=parsed["category_path"],
            edition_options=options,
            description=parsed["description"],
            additional_info=parsed["additional_info"],
            url=parsed["url"],
            image=parsed["image"],
            meta=MetaOut(
                source="ggsel_card",
                healthy=healthy,
                warnings=R.bound_warnings(warnings),
                cached=cached,
            ),
        )
    except ToolError:
        raise
    except Exception as exc:
        log_event("ggsel_card.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"ggsel_card failed: {exc}"), provider="ggsel")


@mcp.tool(
    name="ggsel_search",
    annotations=ToolAnnotations(
        title="GGSel Digital Goods Search",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def ggsel_search(
    query: Annotated[
        str,
        Field(
            min_length=2,
            max_length=200,
            description="Digital goods search query, e.g. 'Cyberpunk 2077', 'Spotify Premium', or 'Steam пополнение'.",
        ),
    ],
    limit: Annotated[int, Field(default=12, ge=1, le=60, description="Maximum items to request in this slice.")] = 12,
    sort: Annotated[
        SortOption,
        Field(
            default="popularity",
            description="Upstream sort order: 'popularity' (default), 'sales', 'price_asc', 'price_desc', or 'rating'.",
        ),
    ] = "popularity",
    currency: Annotated[
        CurrencyOption,
        Field(
            default="RUB",
            description="Quote currency to expose ('RUB', 'USD', or 'EUR'). Non-RUB stays in price_native.",
        ),
    ] = "RUB",
    cursor: Annotated[
        str | None,
        Field(
            default=None,
            max_length=300,
            description="Optional next_cursor string returned by a previous ggsel_search call for cursor pagination.",
        ),
    ] = None,
    ctx: Context | None = None,
) -> GgselSearchResponse:
    """Search GGSel (ggsel.net) digital goods (keys, gifts, subscriptions, top-ups, accounts).

    Uses GGSel's public anonymous search API. Check ``delivery_type`` and ``content_type_id``
    before quoting the cheapest listing: shared accounts, offline activations, and rentals
    cost far less than standalone keys or gifts.

    ``price_rub`` holds genuine RUB prices only; non-RUB quotes populate ``price_native`` +
    ``currency`` with ``price_rub=None``. Missing or inactive prices are ``None``, never ``0``.
    Zero matches return ``healthy=True`` with ``info:no_results``. Listing titles are
    untrusted seller text.

    Full field list and error codes: `guide://ggsel/ggsel_search`.
    """
    return await _run_search(query, limit=limit, sort=sort, currency=currency, cursor=cursor, use_cache=True)


@mcp.tool(
    name="ggsel_card",
    annotations=ToolAnnotations(
        title="GGSel Product Card",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def ggsel_card(
    product_id_or_url: Annotated[
        str,
        Field(
            min_length=1,
            max_length=350,
            description="Numeric GGSel product id (e.g. '3992406') or https://ggsel.net/catalog/product/... URL.",
        ),
    ],
    currency: Annotated[
        CurrencyOption,
        Field(
            default="RUB",
            description="Quote currency to expose ('RUB', 'USD', or 'EUR'). Non-RUB stays in price_native.",
        ),
    ] = "RUB",
    ctx: Context | None = None,
) -> GgselCardResponse:
    """Fetch full digital product details from GGSel (ggsel.net) via its public product API.

    Accepts a bare numeric product id or a canonical ggsel.net product URL; foreign hosts,
    API hosts (``api.ggsel.com``), non-standard ports, and malformed paths are rejected
    before transport.

    Returns availability, currency-separated price, ``delivery_type``, ``region``, seller
    alias and metrics, rating, selectable edition options, and breadcrumbs. Inactive items
    clear prices to ``None`` — never ``0``. Descriptions are untrusted seller text.

    Full field list and error codes: `guide://ggsel/ggsel_card`.
    """
    return await _run_card(product_id_or_url, currency=currency, use_cache=True)


# END_BLOCK_TOOLS


# START_BLOCK_SELFCHECK
# CLI-only drift canary: ``marketplace-mcp doctor`` imports and calls ggsel_selfcheck()
# directly. Deliberately NOT registered as an MCP tool.
async def ggsel_selfcheck(ctx: Context | None = None) -> GgselSelfcheckResponse:
    """Probe GGSel's search and card APIs directly (bypassing cache) and return a tri-state verdict."""
    log_event("ggsel_selfcheck.start")
    checks: dict[str, GgselSelfcheckEntry] = {}
    probe_id: str | None = None

    try:
        search = await _run_search(
            _settings.selfcheck_query,
            limit=5,
            sort="popularity",
            currency="RUB",
            cursor=None,
            use_cache=False,
        )
        priced = [it for it in search.items if it.price_rub is not None]
        reason = R.price_gate(len(search.items), len(priced))
        healthy = bool(search.items) and bool(priced) and search.meta.healthy
        notes: list[str] = []
        if not healthy:
            if not search.items or not priced:
                notes.append("search parsed but produced no RUB-priced items")
            else:
                notes.extend(R.health_warnings(search.meta.warnings) or ["search reported unhealthy metadata"])
        checks["search"] = GgselSelfcheckEntry.model_validate(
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
        checks["search"] = GgselSelfcheckEntry.model_validate({**err_entry, "detail": _redact(str(exc))[:200]})

    if probe_id:
        try:
            card = await _run_card(probe_id, currency="RUB", use_cache=False)
            healthy = bool(card.title) and (card.price_rub is not None or card.in_stock is False) and card.meta.healthy
            notes = []
            if not healthy:
                notes.extend(R.health_warnings(card.meta.warnings) or ["card parsed without usable title or price"])
            checks["card"] = GgselSelfcheckEntry(
                state="healthy" if healthy else "drift",
                detail=(
                    f"id={card.product_id} title={card.title[:35]!r} price={card.price_rub} type={card.delivery_type!r}"
                ),
                notes=notes,
            )
        except Exception as exc:
            err_entry = R.selfcheck_error_entry(exc, baseline=f"card:{probe_id}")
            checks["card"] = GgselSelfcheckEntry.model_validate({**err_entry, "detail": _redact(str(exc))[:200]})
    else:
        checks["card"] = GgselSelfcheckEntry.model_validate(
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

    log_event("ggsel_selfcheck.done", status=status, checks=len(checks))
    return GgselSelfcheckResponse(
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
