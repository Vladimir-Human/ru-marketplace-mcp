"""WMCentre (wmcentre.net / wmcentre.su) MCP connector.

WMCentre is a Russian Digiseller-powered digital-goods marketplace serving clean
UTF-8 SSR HTML anonymously over plain HTTPS (verified live 2026-12-04, no
credentials, no TLS impersonation, no browser):

  - ``GET https://wmcentre.su/search?searchstr=<query>`` -> single strict
    same-host 301 redirect to ``/products/<slug>`` (page N>1: ``-p<N>``) ->
    paginated catalog rows (~12-65 KB HTML).
  - ``GET https://wmcentre.su/item/<id>`` -> single strict same-host 301
    redirect to ``/item/<slug>-<id>`` -> product card with schema.org microdata,
    seller metrics, and aggregate review counters (~26-33 KB HTML).

``wmcentre.net`` redirects to ``wmcentre.su``; ``wmcentre_card`` accepts both
domains on user input while issuing requests only to ``wmcentre.su``.

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC. Use
``log_event`` (stderr).
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose read-only WMCentre digital goods search, product card, and CLI-only tri-state selfcheck.
# SCOPE: Anonymous paced HTTPS reads against wmcentre.su with strict same-host redirect resolution and cooldowns; pure HTML parsing in parser.py.
# DEPENDS: FastMCP; httpx; mcp_core transport/cache/errors/http/pacing/resilience/output_schema/resources; parser; models_output; settings.
# LINKS: M-WMCENTRE; M-HTTP-TIER; M-PACING; M-CACHE; M-RESILIENCE; R-WMCENTRE-CONNECTOR; R-NO-FABRICATION; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; R-NO-MCP-LOGGING; R-INPUT-TRUST.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _polite_wait: Enforce pacing gap via shared Pacer and live _min_gap.
# _get_html_once: Bounded, paced GET with host_cooldowns fast-fail and strict no-retry on HTTP 429.
# _fetch_search_html: Resolve /search?searchstr=... (with 1 strict same-host redirect + pagination) into validated cached HTML.
# _fetch_card_html: Resolve /item/<id> (with 1 strict same-host redirect) into validated cached HTML.
# _search_warnings/_card_warnings: Compute health and informational warnings respecting currency & OOS.
# _run_search/_run_card: Shared search/card execution paths supporting cache bypass for selfcheck.
# wmcentre_search: MCP tool searching WMCentre's digital catalog with pagination.
# wmcentre_card: MCP tool reading one WMCentre product card by numeric id or wmcentre.net/wmcentre.su URL.
# wmcentre_selfcheck: CLI-only tri-state drift canary chaining uncached search -> card; never an MCP tool.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import datetime
import logging
import os
import urllib.parse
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

from wmcentre_connector import parser
from wmcentre_connector.models_output import (
    MetaOut,
    WmcentreCardResponse,
    WmcentreProduct,
    WmcentreSearchResponse,
    WmcentreSelfcheckEntry,
    WmcentreSelfcheckResponse,
)
from wmcentre_connector.settings import get_settings

# START_BLOCK_RUNTIME_STATE
_settings = get_settings()

SERVER_VERSION = "2.12.0"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

FETCH_HOST = parser.FETCH_HOST
SITE_BASE = parser.SITE_BASE
SEARCH_URL = f"{SITE_BASE}/search"
CARD_URL_TEMPLATE = f"{SITE_BASE}/item/{{product_id}}"
DEFAULT_429_COOLDOWN_S = 30.0

HEADERS = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
    "Referer": f"{SITE_BASE}/",
}

mcp = FastMCP(
    name="wmcentre-connector",
    version=SERVER_VERSION,
    instructions=(
        "WMCentre (wmcentre.net / wmcentre.su) digital-goods catalog: game keys, "
        "offline/console activations, subscriptions, and software via anonymous SSR HTML. "
        "Non-RUB prices stay in price_native + currency with price_rub=None; check "
        "delivery_type before comparing prices. Every tool's full field list and error codes "
        "are MCP resources (`guide://<source>/<tool>`); all error codes together are "
        "`marketplace://errors`."
    ),
)

_min_gap = _settings.min_gap
_pacer = Pacer(_min_gap)
_cache: TTLCache[Any] = TTLCache(ttl_s=_settings.cache_ttl, max_entries=256)
# END_BLOCK_RUNTIME_STATE


def _proxy() -> str | None:
    return (_settings.proxy.get_secret_value() or "").strip() or proxy_from_env("WMCENTRE_PROXY")


# START_BLOCK_TRANSPORT
async def _polite_wait() -> None:
    """Space WMCentre HTML reads out via live ``_min_gap``."""
    await polite_wait(_pacer, _min_gap)


# START_CONTRACT: _get_html_once
# PURPOSE: Execute a paced, byte-capped GET on wmcentre.su without auto-following redirects, enforcing host_cooldowns and strict no-retry on 429.
# INPUTS: AsyncClient, URL, byte cap, retry count, and backoff.
# OUTPUTS: (status_code, body_text, location_header, retry_after_s) tuple.
# SIDE_EFFECTS: Checks/updates host_cooldowns(), paces requests via _pacer, issues read-only HTTPS GETs.
# END_CONTRACT: _get_html_once
async def _get_html_once(
    client: httpx.AsyncClient,
    url: str,
    *,
    max_bytes: int,
    retries: int,
    backoff_s: float,
) -> tuple[int, str, str | None, float | None]:
    """GET one wmcentre.su URL with host cooldown enforcement, byte cap, and bounded gateway retries."""
    active_cd = host_cooldowns().active(FETCH_HOST)
    if active_cd is not None:
        raise_tool_error(RateLimitedError("wmcentre", retry_after_s=active_cd.remaining_s))

    attempt = 0
    last_exc: Exception | None = None
    last_result: tuple[int, str, str | None, float | None] | None = None
    while attempt <= retries:
        await _polite_wait()
        try:
            request = client.build_request("GET", url)
            response = await client.send(request, stream=True)
            try:
                limit = min(max_bytes, 64_000) if response.status_code >= 400 else max_bytes
                text = await read_capped_text(response, limit)
                loc = response.headers.get("location")
                retry_after = parse_retry_after(response.headers.get("retry-after"))
                result = (response.status_code, text, loc, retry_after)
            finally:
                await response.aclose()

            if response.status_code == 429:
                delay = retry_after if (retry_after is not None and retry_after > 0) else DEFAULT_429_COOLDOWN_S
                _pacer.record_refusal()
                host_cooldowns().record(FETCH_HOST, delay, reason="rate_limited", status_code=429)
                return 429, text, loc, delay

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
    raise last_exc if last_exc else RuntimeError("GET request failed without an exception")


def _raise_transport_exception(exc: Exception, label: str) -> None:
    detail = _redact(str(exc)).strip() or "(no message)"
    if isinstance(exc, httpx.TimeoutException):
        raise_tool_error(UpstreamTimeoutError(f"{label}: {type(exc).__name__}: {detail}", provider="wmcentre"))
    raise_tool_error(TransportDownError(f"{label}: {type(exc).__name__}: {detail}", provider="wmcentre"))


def _classify_http_status(status: int, text: str, label: str, *, retry_after: float | None = None) -> None:
    if status == 429:
        delay = retry_after if (retry_after is not None and retry_after > 0) else DEFAULT_429_COOLDOWN_S
        if host_cooldowns().active(FETCH_HOST) is None:
            _pacer.record_refusal()
            host_cooldowns().record(FETCH_HOST, delay, reason="rate_limited", status_code=429)
        raise_tool_error(RateLimitedError("wmcentre", retry_after_s=delay))
    if status == 404:
        raise_tool_error(NotFoundError(f"{label}: resource not found (HTTP 404)", provider="wmcentre"))
    if status in (401, 403):
        _pacer.record_refusal()
        raise_tool_error(
            TransportDownError(
                f"{label}: upstream refused request (HTTP {status})", provider="wmcentre", status_code=status
            )
        )
    if status >= 500:
        _pacer.record_refusal()
        raise_tool_error(
            TransportDownError(
                f"{label}: upstream HTTP {status} after retries", provider="wmcentre", status_code=status
            )
        )
    if status != 200:
        raise_tool_error(
            TransportDownError(f"{label}: unexpected HTTP {status}", provider="wmcentre", status_code=status)
        )
    if not text.strip():
        raise_tool_error(TransportDownError(f"{label}: empty response body", provider="wmcentre", status_code=status))


# END_BLOCK_TRANSPORT


# START_BLOCK_VALIDATED_CACHE
def _to_product(row: dict[str, Any]) -> WmcentreProduct:
    return WmcentreProduct(
        product_id=row["product_id"],
        title=row["title"],
        price_rub=row["price_rub"],
        price_native=row["price_native"],
        currency=row["currency"],
        old_price_rub=row["old_price_rub"],
        discount_percent=row["discount_percent"],
        delivery_type=row["delivery_type"],
        region=row["region"],
        in_stock=row["in_stock"],
        sales_count=row["sales_count"],
        sales_label=row["sales_label"],
        seller_name=row["seller_name"],
        category_path=row["category_path"],
        url=row["url"],
        image=row["image"],
    )


def _item_has_price(item: WmcentreProduct) -> bool:
    return item.price_rub is not None or item.price_native is not None


def _search_warnings(parsed: dict[str, Any], items: list[WmcentreProduct], query_text: str) -> list[str]:
    """Compute health and info warnings for a parsed WMCentre search page."""
    warnings: list[str] = list(parsed["parser_warnings"])
    if items:
        rub_items = [it for it in items if it.currency in (None, "RUB")]
        native_items = [it for it in items if it.currency not in (None, "RUB")]
        if rub_items:
            warnings.extend(R.validate_items(rub_items, require_title=True))
        if native_items:
            warnings.extend(R.validate_items(native_items, require_title=True, price_key="price_native"))
        in_stock_items = [it for it in items if it.in_stock is not False]
        if not in_stock_items:
            warnings.append("info:all_out_of_stock: every matching item is currently unavailable")
        elif all(not _item_has_price(it) for it in in_stock_items):
            warnings.append("no_prices_on_page: every in-stock item lacks a readable price — likely HTML drift")
    else:
        warnings.append(f"info:no_results: WMCentre found nothing for {query_text!r}")
    return warnings


def _card_warnings(parsed: dict[str, Any]) -> list[str]:
    """Compute health and info warnings for a parsed WMCentre product card."""
    warnings: list[str] = list(parsed["parser_warnings"])
    has_price = parsed["price_rub"] is not None or parsed["price_native"] is not None
    if parsed["in_stock"] is False:
        warnings.append("info:out_of_stock: product is currently unavailable on WMCentre (price is null)")
    elif not has_price:
        warnings.append("no_price: in-stock product carries no readable price on WMCentre")
    price_key = "price_native" if parsed.get("currency") not in (None, "RUB") else None
    warnings.extend(R.validate_offer(parsed, require_title=True, price_key=price_key))
    return warnings


def _cacheable_search(html_text: str, page: int, limit: int) -> bool:
    """Admit search HTML into the TTL cache only when parsed and healthy (R-CACHE-VALIDATED)."""
    try:
        parsed = parser.parse_search_html(html_text, page=page)
        if parsed["status"] == "challenge":
            return False
        items = [_to_product(row) for row in parsed["items"][:limit]]
        return not R.health_warnings(_search_warnings(parsed, items, ""))
    except Exception:
        return False


def _cacheable_card(html_text: str, requested_id: str) -> bool:
    """Admit card HTML into the TTL cache only when parsed and healthy (R-CACHE-VALIDATED)."""
    try:
        parsed = parser.parse_card_html(html_text, requested_id=requested_id)
        if parsed.get("status") != "ok":
            return False
        return not R.health_warnings(_card_warnings(parsed))
    except Exception:
        return False


async def _fetch_search_html(query: str, page: int, limit: int, *, use_cache: bool = True) -> tuple[str, bool]:
    """Fetch WMCentre search HTML via ``/search?searchstr=...`` + at most 1 strict same-host redirect."""
    cache_key = f"search:{query.lower()}:{page}"
    if use_cache:
        cached = _cache.get(cache_key)
        if isinstance(cached, str):
            return cached, True

    search_url = f"{SEARCH_URL}?{urllib.parse.urlencode({'searchstr': query})}"

    async def fetch() -> str:
        log_event("wmcentre_search.http", url=search_url, page=page, level=logging.DEBUG, logger_name=__name__)
        client = build_client(timeout_s=_settings.timeout, headers=HEADERS, proxy=_proxy())
        async with client:
            try:
                status, text, loc, retry_after = await _get_html_once(
                    client,
                    search_url,
                    max_bytes=_settings.max_body_bytes,
                    retries=_settings.net_retries,
                    backoff_s=_settings.net_backoff_s,
                )
                if status in (301, 302, 303, 307, 308):
                    target = parser.validate_same_host_redirect(loc)
                    if target is None:
                        _pacer.record_refusal()
                        raise_tool_error(
                            TransportDownError(
                                f"wmcentre_search: refused redirect to unallowed location {loc!r}",
                                provider="wmcentre",
                                status_code=status,
                            )
                        )
                        raise AssertionError("unreachable")  # pragma: no cover
                    target = parser.build_paged_products_url(target, page)
                    status, text, _loc2, retry_after = await _get_html_once(
                        client,
                        target,
                        max_bytes=_settings.max_body_bytes,
                        retries=_settings.net_retries,
                        backoff_s=_settings.net_backoff_s,
                    )
            except ToolError:
                raise
            except (httpx.TransportError, BodyTooLargeError) as exc:
                _raise_transport_exception(exc, "wmcentre_search")
                raise AssertionError("unreachable") from exc  # pragma: no cover

        _classify_http_status(status, text, "wmcentre_search", retry_after=retry_after)
        if parser.looks_like_challenge(text):
            _pacer.record_refusal()
            raise_tool_error(
                TransportDownError(
                    "wmcentre_search: blocked by anti-bot/WAF HTML challenge",
                    provider="wmcentre",
                    status_code=status,
                )
            )
        _pacer.record_success()
        host_cooldowns().clear(FETCH_HOST)
        return text

    if not use_cache:
        return await fetch(), False

    html_text = await _cache.get_or_fetch(
        cache_key,
        fetch,
        cache_if=lambda body: _cacheable_search(body, page, limit),
    )
    return html_text, False


async def _fetch_card_html(product_id: str, *, use_cache: bool = True) -> tuple[str, bool]:
    """Fetch WMCentre card HTML via ``/item/<id>`` + at most 1 strict same-host redirect."""
    cache_key = f"card:{product_id}"
    if use_cache:
        cached = _cache.get(cache_key)
        if isinstance(cached, str):
            return cached, True

    url = CARD_URL_TEMPLATE.format(product_id=product_id)

    async def fetch() -> str:
        log_event("wmcentre_card.http", url=url, level=logging.DEBUG, logger_name=__name__)
        client = build_client(timeout_s=_settings.timeout, headers=HEADERS, proxy=_proxy())
        async with client:
            try:
                status, text, loc, retry_after = await _get_html_once(
                    client,
                    url,
                    max_bytes=_settings.max_body_bytes,
                    retries=_settings.net_retries,
                    backoff_s=_settings.net_backoff_s,
                )
                if status in (301, 302, 303, 307, 308):
                    target = parser.validate_same_host_redirect(loc)
                    if target is None:
                        _pacer.record_refusal()
                        raise_tool_error(
                            TransportDownError(
                                f"wmcentre_card: refused redirect to unallowed location {loc!r}",
                                provider="wmcentre",
                                status_code=status,
                            )
                        )
                        raise AssertionError("unreachable")  # pragma: no cover
                    status, text, _loc2, retry_after = await _get_html_once(
                        client,
                        target,
                        max_bytes=_settings.max_body_bytes,
                        retries=_settings.net_retries,
                        backoff_s=_settings.net_backoff_s,
                    )
            except ToolError:
                raise
            except (httpx.TransportError, BodyTooLargeError) as exc:
                _raise_transport_exception(exc, "wmcentre_card")
                raise AssertionError("unreachable") from exc  # pragma: no cover

        _classify_http_status(status, text, "wmcentre_card", retry_after=retry_after)
        if parser.looks_like_challenge(text):
            _pacer.record_refusal()
            raise_tool_error(
                TransportDownError(
                    "wmcentre_card: blocked by anti-bot/WAF HTML challenge",
                    provider="wmcentre",
                    status_code=status,
                )
            )
        _pacer.record_success()
        host_cooldowns().clear(FETCH_HOST)
        return text

    if not use_cache:
        return await fetch(), False

    html_text = await _cache.get_or_fetch(
        cache_key,
        fetch,
        cache_if=lambda body: _cacheable_card(body, product_id),
    )
    return html_text, False


# END_BLOCK_VALIDATED_CACHE


# START_BLOCK_TOOLS
async def _run_search(query: str, *, page: int, limit: int, use_cache: bool) -> WmcentreSearchResponse:
    """Shared implementation for ``wmcentre_search`` and uncached ``wmcentre_selfcheck``."""
    text = (query or "").strip()
    if len(text) < 2:
        raise_tool_error(BadRequestError("query must be at least 2 non-space characters"))

    log_event("wmcentre_search.start", query=text, page=page, limit=limit)
    try:
        html_text, cached = await _fetch_search_html(text, page, limit, use_cache=use_cache)
        try:
            parsed = parser.parse_search_html(html_text, page=page)
        except ValueError as exc:
            if use_cache:
                _cache.invalidate(f"search:{text.lower()}:{page}")
            raise_tool_error(ParserDriftError(f"wmcentre_search: {exc}", provider="wmcentre"))
            raise AssertionError("unreachable") from exc  # pragma: no cover

        if parsed["status"] == "challenge":
            if use_cache:
                _cache.invalidate(f"search:{text.lower()}:{page}")
            _pacer.record_refusal()
            raise_tool_error(
                TransportDownError("wmcentre_search: anti-bot challenge in HTML body", provider="wmcentre")
            )

        items = [_to_product(row) for row in parsed["items"][:limit]]
        warnings = _search_warnings(parsed, items, text)
        healthy = not R.health_warnings(warnings)
        log_event(
            "wmcentre_search.done", query=text, returned=len(items), total=parsed["total_available"], cached=cached
        )
        return WmcentreSearchResponse(
            query=text,
            page=page,
            total_available=parsed["total_available"],
            has_next_page=parsed["has_next_page"],
            returned=len(items),
            items=items,
            meta=MetaOut(
                source="wmcentre_search",
                healthy=healthy,
                warnings=R.bound_warnings(warnings),
                cached=cached,
            ),
        )
    except ToolError:
        raise
    except Exception as exc:
        log_event("wmcentre_search.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"wmcentre_search failed: {exc}"), provider="wmcentre")


async def _run_card(product_id_or_url: str, *, use_cache: bool) -> WmcentreCardResponse:
    """Shared implementation for ``wmcentre_card`` and uncached ``wmcentre_selfcheck``."""
    pid = parser.extract_product_id(product_id_or_url)
    if not pid:
        raise_tool_error(
            BadRequestError(
                f"invalid product_id_or_url {product_id_or_url!r}: expected numeric WMCentre item id or "
                "https://wmcentre.net/item/... / https://wmcentre.su/item/... URL"
            )
        )

    log_event("wmcentre_card.start", product_id=pid)
    try:
        html_text, cached = await _fetch_card_html(pid, use_cache=use_cache)
        try:
            parsed = parser.parse_card_html(html_text, requested_id=pid)
        except ValueError as exc:
            if use_cache:
                _cache.invalidate(f"card:{pid}")
            raise_tool_error(ParserDriftError(f"wmcentre_card: {exc}", provider="wmcentre"))
            raise AssertionError("unreachable") from exc  # pragma: no cover

        if parsed["status"] == "challenge":
            if use_cache:
                _cache.invalidate(f"card:{pid}")
            _pacer.record_refusal()
            raise_tool_error(TransportDownError("wmcentre_card: anti-bot challenge in HTML body", provider="wmcentre"))

        warnings = _card_warnings(parsed)
        healthy = not R.health_warnings(warnings)
        log_event(
            "wmcentre_card.done",
            product_id=pid,
            price_rub=parsed["price_rub"],
            in_stock=parsed["in_stock"],
            cached=cached,
        )
        return WmcentreCardResponse(
            product_id=parsed["product_id"],
            title=parsed["title"],
            price_rub=parsed["price_rub"],
            price_native=parsed["price_native"],
            currency=parsed["currency"],
            old_price_rub=parsed["old_price_rub"],
            discount_percent=parsed["discount_percent"],
            delivery_type=parsed["delivery_type"],
            region=parsed["region"],
            in_stock=parsed["in_stock"],
            sales_count=parsed["sales_count"],
            sales_label=parsed["sales_label"],
            refunds_count=parsed["refunds_count"],
            review_count=parsed["review_count"],
            good_feedback=parsed["good_feedback"],
            bad_feedback=parsed["bad_feedback"],
            seller_name=parsed["seller_name"],
            updated_at=parsed["updated_at"],
            description=parsed["description"],
            url=parsed["url"],
            image=parsed["image"],
            meta=MetaOut(
                source="wmcentre_card",
                healthy=healthy,
                warnings=R.bound_warnings(warnings),
                cached=cached,
            ),
        )
    except ToolError:
        raise
    except Exception as exc:
        log_event("wmcentre_card.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"wmcentre_card failed: {exc}"), provider="wmcentre")


@mcp.tool(
    name="wmcentre_search",
    annotations=ToolAnnotations(
        title="WMCentre Digital Goods Search",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def wmcentre_search(
    query: Annotated[
        str,
        Field(
            min_length=2,
            max_length=200,
            description="Digital goods search query, e.g. 'Cyberpunk 2077', 'Ведьмак 3', or 'Windows 11 Pro'.",
        ),
    ],
    page: Annotated[int, Field(default=1, ge=1, le=20, description="1-based page number.")] = 1,
    limit: Annotated[int, Field(default=12, ge=1, le=40, description="Maximum items to return from this page.")] = 12,
    ctx: Context | None = None,
) -> WmcentreSearchResponse:
    """Search WMCentre (wmcentre.net / wmcentre.su) digital goods via anonymous SSR HTML.

    Returns digital game keys, offline/console activations, subscriptions, and software
    listings with visible prices, category breadcrumbs, seller aliases, and sales labels.
    Check ``delivery_type`` before comparing prices: offline accounts and P2/P3 console
    activations cost far less than standalone keys.

    ``price_rub`` holds genuine RUB prices only; non-RUB prices populate ``price_native``
    + ``currency`` with ``price_rub=None``. Missing or unavailable prices are ``None``,
    never ``0``. Zero matches return ``healthy=True`` with ``info:no_results``.

    Full field list and error codes: `guide://wmcentre/wmcentre_search`.
    """
    return await _run_search(query, page=page, limit=limit, use_cache=True)


@mcp.tool(
    name="wmcentre_card",
    annotations=ToolAnnotations(
        title="WMCentre Product Card",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def wmcentre_card(
    product_id_or_url: Annotated[
        str,
        Field(
            min_length=1,
            max_length=350,
            description="Numeric WMCentre item id (e.g. '3564688') or wmcentre.net / wmcentre.su /item/... URL.",
        ),
    ],
    ctx: Context | None = None,
) -> WmcentreCardResponse:
    """Fetch full digital product details from WMCentre (wmcentre.net / wmcentre.su).

    Accepts a bare numeric item id or a canonical wmcentre.net / wmcentre.su item URL;
    foreign hosts, non-standard ports, userinfo, and malformed paths are rejected before
    transport. Parses strictly inside ``<article class='node'>`` so recommendation rails
    cannot leak into prices or titles.

    Returns availability, visible currency-separated price, ``delivery_type``, ``region``,
    seller alias, aggregate ``good_feedback``/``bad_feedback``/``refunds_count``, and
    plain-text description. Unavailable cards clear prices to ``None`` — never ``0``.

    Full field list and error codes: `guide://wmcentre/wmcentre_card`.
    """
    return await _run_card(product_id_or_url, use_cache=True)


# END_BLOCK_TOOLS


# START_BLOCK_SELFCHECK
# CLI-only drift canary: ``marketplace-mcp doctor`` imports and calls wmcentre_selfcheck()
# directly. Deliberately NOT registered as an MCP tool.
async def wmcentre_selfcheck(ctx: Context | None = None) -> WmcentreSelfcheckResponse:
    """Probe WMCentre search and card pages directly (bypassing cache) and return a tri-state verdict."""
    log_event("wmcentre_selfcheck.start")
    checks: dict[str, WmcentreSelfcheckEntry] = {}
    probe_id: str | None = None

    try:
        search = await _run_search(_settings.selfcheck_query, page=1, limit=5, use_cache=False)
        priced = [it for it in search.items if it.price_rub is not None]
        reason = R.price_gate(len(search.items), len(priced))
        healthy = bool(search.items) and bool(priced) and search.meta.healthy
        notes: list[str] = []
        if not healthy:
            if not search.items or not priced:
                notes.append("search parsed but produced no RUB-priced items")
            else:
                notes.extend(R.health_warnings(search.meta.warnings) or ["search reported unhealthy metadata"])
        checks["search"] = WmcentreSelfcheckEntry.model_validate(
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
        checks["search"] = WmcentreSelfcheckEntry.model_validate({**err_entry, "detail": _redact(str(exc))[:200]})

    if probe_id:
        try:
            card = await _run_card(probe_id, use_cache=False)
            healthy = bool(card.title) and (card.price_rub is not None or card.in_stock is False) and card.meta.healthy
            notes = []
            if not healthy:
                notes.extend(R.health_warnings(card.meta.warnings) or ["card parsed without usable title or price"])
            checks["card"] = WmcentreSelfcheckEntry(
                state="healthy" if healthy else "drift",
                detail=(
                    f"id={card.product_id} title={card.title[:35]!r} price={card.price_rub} type={card.delivery_type!r}"
                ),
                notes=notes,
            )
        except Exception as exc:
            err_entry = R.selfcheck_error_entry(exc, baseline=f"card:{probe_id}")
            checks["card"] = WmcentreSelfcheckEntry.model_validate({**err_entry, "detail": _redact(str(exc))[:200]})
    else:
        checks["card"] = WmcentreSelfcheckEntry.model_validate(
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

    log_event("wmcentre_selfcheck.done", status=status, checks=len(checks))
    return WmcentreSelfcheckResponse(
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
