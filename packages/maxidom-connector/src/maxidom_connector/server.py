"""Maxidom (www.maxidom.ru) MCP connector.

Maxidom serves anonymous Bitrix SSR HTML on ``https://www.maxidom.ru/search/catalog/?q=<q>``
and ``/catalog/<section>/<code>/`` (verified live 2026-12-04; Yandex SmartCaptcha is
preloaded dormant on healthy pages and must not trigger false challenge errors).

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC.
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose read-only Maxidom DIY search, product cards, and CLI-only tri-state selfcheck over anonymous HTTPS.
# SCOPE: Paced HTTPS GET reads with host_cooldowns, validated TTL cache, and pure comment-safe HTML parsing in parser.py.
# DEPENDS: FastMCP; httpx; mcp_core cache/errors/http/logging/output_schema/pacing/redact/resilience/resources/transport; parser; models_output; settings.
# LINKS: M-MAXIDOM; M-HTTP-TIER; M-PACING; M-CACHE; M-RESILIENCE; R-MAXIDOM-CONNECTOR; R-NO-FABRICATION; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _get_html_with_retries: Bounded, paced GET enforcing host_cooldowns, strict no-retry on 429, and byte caps.
# _classify_html_response: Map HTTP/captcha statuses onto typed ToolErrors and update pacer/cooldowns on 200.
# _search_warnings/_card_warnings: Compute health and info warnings (all-OOS stays healthy=True).
# _cacheable_search/_cacheable_card: Admit only healthy parsed payloads into TTL cache.
# _run_search/_run_card: Shared tool and uncached selfcheck execution paths.
# maxidom_search: MCP tool searching Maxidom's DIY catalog.
# maxidom_card: MCP tool reading one Maxidom product card by code or URL.
# maxidom_selfcheck: CLI-only tri-state drift canary chaining uncached search -> card; not an MCP tool.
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

from maxidom_connector import parser
from maxidom_connector.models_output import (
    MaxidomCardResponse,
    MaxidomProduct,
    MaxidomSearchResponse,
    MaxidomSelfcheckEntry,
    MaxidomSelfcheckResponse,
    MaxidomSpec,
    MetaOut,
)
from maxidom_connector.settings import get_settings

# START_BLOCK_RUNTIME_STATE
_settings = get_settings()

SERVER_VERSION = "2.12.0"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

FETCH_HOST = "www.maxidom.ru"
SEARCH_URL = f"{parser.SITE_BASE}/search/catalog/"
DEFAULT_429_COOLDOWN_S = 30.0

HEADERS = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9",
    "Referer": f"{parser.SITE_BASE}/",
}

mcp = FastMCP(
    name="maxidom-connector",
    version=SERVER_VERSION,
    instructions=(
        "Maxidom (www.maxidom.ru) DIY & home improvement catalog: search and product cards. "
        "Every tool's full field list and error codes are MCP resources (`guide://<source>/<tool>`); "
        "all error codes together are `marketplace://errors`."
    ),
)

_min_gap = _settings.min_gap
_pacer = Pacer(_min_gap)
_cache: TTLCache[Any] = TTLCache(ttl_s=_settings.cache_ttl, max_entries=256)


def _proxy() -> str | None:
    return (_settings.proxy.get_secret_value() or "").strip() or proxy_from_env("MAXIDOM_PROXY")


# END_BLOCK_RUNTIME_STATE


# START_BLOCK_TRANSPORT
async def _get_html_with_retries(
    client: httpx.AsyncClient,
    url: str,
    *,
    max_bytes: int,
    retries: int,
    backoff_s: float,
) -> tuple[int, str, float | None]:
    """GET HTML with host_cooldowns fast-fail, pacing, byte cap, and strict no-retry on 429."""
    active = host_cooldowns().active(FETCH_HOST)
    if active is not None:
        raise_tool_error(RateLimitedError("maxidom", retry_after_s=active.remaining_s))

    attempt = 0
    last_exc: Exception | None = None
    last_result: tuple[int, str, float | None] | None = None
    while attempt <= retries:
        await _pacer.wait(min_gap=_min_gap)
        try:
            request = client.build_request("GET", url)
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
    raise last_exc if last_exc else RuntimeError("GET request failed without an exception")


def _raise_transport_exception(exc: Exception, label: str) -> None:
    detail = _redact(str(exc)).strip() or "(no message)"
    if isinstance(exc, httpx.TimeoutException):
        raise_tool_error(UpstreamTimeoutError(f"{label}: {type(exc).__name__}: {detail}", provider="maxidom"))
    raise_tool_error(TransportDownError(f"{label}: {type(exc).__name__}: {detail}", provider="maxidom"))


def _record_success() -> None:
    _pacer.record_success()
    host_cooldowns().clear(FETCH_HOST)
    host_cooldowns().clear_source("maxidom")


def _classify_html_response(status: int, text: str, retry_after: float | None, label: str) -> str:
    if status == 429:
        delay = retry_after if (retry_after is not None and retry_after > 0) else DEFAULT_429_COOLDOWN_S
        _pacer.record_refusal()
        host_cooldowns().record(FETCH_HOST, delay, reason="rate_limited", status_code=429)
        raise_tool_error(RateLimitedError("maxidom", retry_after_s=delay))
    if status == 404:
        raise_tool_error(NotFoundError(f"{label}: resource not found (HTTP 404)", provider="maxidom"))
    if parser.looks_like_challenge(text) and status in (200, 401, 403, 503):
        _pacer.record_refusal()
        raise_tool_error(
            ChallengeRequiredError(
                f"{label}: blocked by SmartCaptcha/WAF challenge (HTTP {status})",
                provider="maxidom",
                challenge_type="smartcaptcha",
            )
        )
    if status != 200:
        if status in (401, 403):
            _pacer.record_refusal()
        raise_tool_error(TransportDownError(f"{label}: upstream HTTP {status}", provider="maxidom", status_code=status))
    if not text.strip():
        raise_tool_error(TransportDownError(f"{label}: empty response body", provider="maxidom", status_code=status))

    return text


async def _fetch_html(url: str, label: str) -> str:
    active = host_cooldowns().active_for_hosts(parser.PAGE_HOSTS, source="maxidom")
    if active is not None:
        raise_tool_error(RateLimitedError("maxidom", retry_after_s=active.remaining_s))
    log_event(f"{label}.http", url=url[:140], level=logging.DEBUG, logger_name=__name__)
    client = build_client(timeout_s=_settings.timeout, headers=HEADERS, proxy=_proxy())
    async with client:
        try:
            status, text, retry_after = await _get_html_with_retries(
                client,
                url,
                max_bytes=_settings.max_body_bytes,
                retries=_settings.net_retries,
                backoff_s=_settings.net_backoff_s,
            )
        except (httpx.TransportError, BodyTooLargeError) as exc:
            _raise_transport_exception(exc, label)
            raise AssertionError("unreachable") from exc  # pragma: no cover
    return _classify_html_response(status, text, retry_after, label)


# END_BLOCK_TRANSPORT


# START_BLOCK_VALIDATED_CACHE
def _to_product(row: dict[str, Any]) -> MaxidomProduct:
    return MaxidomProduct(
        product_id=row["product_id"],
        title=row["title"],
        price_rub=row["price_rub"],
        price_unit=row["price_unit"],
        old_price_rub=row["old_price_rub"],
        discount_percent=row["discount_percent"],
        secondary_price_rub=row["secondary_price_rub"],
        secondary_price_unit=row["secondary_price_unit"],
        club_price_rub=row["club_price_rub"],
        in_stock=row["in_stock"],
        availability_text=row["availability_text"],
        brief_specs=[MaxidomSpec(**s) for s in row.get("brief_specs", [])],
        url=row["url"],
        image=row["image"],
    )


def _search_warnings(items: list[MaxidomProduct], query_text: str) -> list[str]:
    warnings: list[str] = []
    if not items:
        warnings.append(f"info:no_results: Maxidom found nothing for {query_text!r}")
        return warnings
    validated_rows = [
        {**item.model_dump(), "price_rub": item.club_price_rub}
        if (item.in_stock is not False and item.price_rub is None and item.club_price_rub is not None)
        else item
        for item in items
    ]
    warnings.extend(R.validate_items(validated_rows, require_title=True))
    in_stock_items = [item for item in items if item.in_stock is not False]
    if not in_stock_items:
        warnings.append("info:all_out_of_stock: every matching Maxidom item is currently unavailable")
    elif all(item.price_rub is None for item in in_stock_items):
        if all(item.club_price_rub is not None for item in in_stock_items):
            warnings.append("info:card_price_only: in-stock items carry only conditional card prices")
        else:
            warnings.append("no_prices_on_page: every in-stock item lacks a readable price — likely HTML drift")
    return warnings


def _card_warnings(parsed: dict[str, Any]) -> list[str]:
    warnings: list[str] = []
    card_only = (
        parsed["in_stock"] is not False and parsed["price_rub"] is None and parsed.get("club_price_rub") is not None
    )
    if parsed["in_stock"] is False:
        warnings.append("info:out_of_stock: product is currently unavailable on Maxidom (price_rub is null)")
    elif parsed["price_rub"] is None:
        if card_only:
            warnings.append("info:card_price_only: card carries only a conditional card price (price_rub is null)")
        else:
            warnings.append("no_price: in-stock product carries no readable price on Maxidom")
    offer_check = {**parsed, "price_rub": parsed["club_price_rub"]} if card_only else parsed
    warnings.extend(R.validate_offer(offer_check, require_title=True))
    return warnings


def _cacheable_search(html_text: Any, limit: int, *, page: int = 1) -> bool:
    if not isinstance(html_text, str):
        return False
    try:
        parsed = parser.parse_search_html(html_text)
        total = parsed["total_available"]
        if page == 1 and not parsed["items"] and total is not None and total > 0:
            return False
        items = [_to_product(row) for row in parsed["items"][:limit]]
        return not R.health_warnings(_search_warnings(items, ""))
    except Exception:
        return False


def _cacheable_card(parsed: Any) -> bool:
    if not isinstance(parsed, dict) or not parsed.get("product_id"):
        return False
    return not R.health_warnings(_card_warnings(parsed))


# END_BLOCK_VALIDATED_CACHE


# START_BLOCK_TOOLS
async def _run_search(query: str, *, page: int, limit: int, use_cache: bool) -> MaxidomSearchResponse:
    text = (query or "").strip()
    if len(text) < 2:
        raise_tool_error(BadRequestError("query must be at least 2 non-space characters"))

    params = f"q={urllib.parse.quote(text)}" + (f"&PAGEN_10={page}" if page > 1 else "")
    url = f"{SEARCH_URL}?{params}"
    cache_key = f"search:{text.lower()}:{page}:{limit}"
    log_event("maxidom_search.start", query=text[:60], page=page, limit=limit)
    try:
        cached = False
        if use_cache:
            hit = _cache.get(cache_key)
            if hit is not None:
                html_text, cached = hit, True
            else:
                html_text = await _cache.get_or_fetch(
                    cache_key,
                    lambda: _fetch_html(url, "maxidom_search"),
                    cache_if=lambda raw: _cacheable_search(raw, limit, page=page),
                )
        else:
            html_text = await _fetch_html(url, "maxidom_search")

        try:
            parsed = parser.parse_search_html(html_text)
        except ValueError as exc:
            if use_cache:
                _cache.invalidate(cache_key)
            raise_tool_error(ParserDriftError(f"maxidom_search: {exc}", provider="maxidom"))
            raise AssertionError("unreachable") from exc  # pragma: no cover

        total = parsed["total_available"]
        if page == 1 and not parsed["items"] and total is not None and total > 0:
            if use_cache:
                _cache.invalidate(cache_key)
            raise_tool_error(
                ParserDriftError(
                    f"maxidom_search: page 1 returned 0 tiles while upstream reported productCount={total}",
                    provider="maxidom",
                )
            )
        if not cached:
            _record_success()

        items = [_to_product(row) for row in parsed["items"][:limit]]
        warnings = _search_warnings(items, text)
        has_next = bool(items) and total is not None and ((page - 1) * 30 + len(items)) < total
        healthy = not R.health_warnings(warnings)
        log_event("maxidom_search.done", query=text[:60], returned=len(items), total=total, cached=cached)
        return MaxidomSearchResponse(
            query=text,
            page=page,
            total_available=total,
            has_next_page=has_next,
            returned=len(items),
            items=items,
            meta=MetaOut(
                source="maxidom_search",
                healthy=healthy,
                warnings=R.bound_warnings(warnings),
                cached=cached,
            ),
        )
    except ToolError:
        raise
    except Exception as exc:
        log_event("maxidom_search.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"maxidom_search failed: {exc}"), provider="maxidom")


async def _fetch_parsed_card(code: str, supplied_path: str | None) -> dict[str, Any]:
    card_path = supplied_path
    if card_path is None:
        resolve_url = f"{SEARCH_URL}?q={urllib.parse.quote(code)}"
        search_html = await _fetch_html(resolve_url, "maxidom_card")
        try:
            search_parsed = parser.parse_search_html(search_html)
        except ValueError as exc:
            raise_tool_error(ParserDriftError(f"maxidom_card: {exc}", provider="maxidom"))
            raise AssertionError("unreachable") from exc  # pragma: no cover
        matched = next((row for row in search_parsed["items"] if row.get("product_id") == code), None)
        if matched and matched.get("url"):
            card_path = parser.strict_page_url_path(matched["url"], parser.PAGE_HOSTS)
    if card_path is None:
        raise_tool_error(NotFoundError(f"maxidom_card: product code {code} not found", provider="maxidom"))

    card_url = f"{parser.SITE_BASE}{card_path}"
    card_html = await _fetch_html(card_url, "maxidom_card")
    try:
        parsed_card = parser.parse_card_html(card_html, requested_code=code, canonical_url=card_url)
    except ValueError as exc:
        raise_tool_error(ParserDriftError(f"maxidom_card: {exc}", provider="maxidom"))
        raise AssertionError("unreachable") from exc  # pragma: no cover
    _record_success()
    return parsed_card


async def _run_card(product_id_or_url: str, *, use_cache: bool) -> MaxidomCardResponse:
    code, supplied_path = parser.extract_code_and_path(product_id_or_url)
    if not code:
        raise_tool_error(
            BadRequestError(
                f"invalid product_id_or_url {product_id_or_url!r}: expected numeric Maxidom code (6..12 digits) or "
                "https://www.maxidom.ru/catalog/<section>/<code>/ URL"
            )
        )

    cache_key = f"card:{code}"
    log_event("maxidom_card.start", code=code)
    try:
        cached = False
        if use_cache:
            hit = _cache.get(cache_key)
            if isinstance(hit, dict):
                parsed, cached = hit, True
            else:
                parsed = await _cache.get_or_fetch(
                    cache_key,
                    lambda: _fetch_parsed_card(code, supplied_path),
                    cache_if=_cacheable_card,
                )
        else:
            parsed = await _fetch_parsed_card(code, supplied_path)

        warnings = _card_warnings(parsed)
        healthy = not R.health_warnings(warnings)
        log_event("maxidom_card.done", code=code, price=parsed["price_rub"], in_stock=parsed["in_stock"], cached=cached)
        return MaxidomCardResponse(
            product_id=parsed["product_id"],
            mpn=parsed["mpn"],
            title=parsed["title"],
            brand=parsed["brand"],
            category=parsed["category"],
            price_rub=parsed["price_rub"],
            price_unit=parsed["price_unit"],
            old_price_rub=parsed["old_price_rub"],
            discount_percent=parsed["discount_percent"],
            secondary_price_rub=parsed["secondary_price_rub"],
            secondary_price_unit=parsed["secondary_price_unit"],
            club_price_rub=parsed["club_price_rub"],
            in_stock=parsed["in_stock"],
            availability_text=parsed["availability_text"],
            specs=[MaxidomSpec(**s) for s in parsed.get("specs", [])],
            url=parsed["url"],
            image=parsed["image"],
            meta=MetaOut(
                source="maxidom_card",
                healthy=healthy,
                warnings=R.bound_warnings(warnings),
                cached=cached,
            ),
        )
    except ToolError:
        raise
    except Exception as exc:
        log_event("maxidom_card.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"maxidom_card failed: {exc}"), provider="maxidom")


@mcp.tool(
    name="maxidom_search",
    title="Maxidom DIY Search",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def maxidom_search(
    query: Annotated[
        str,
        Field(
            min_length=2, max_length=200, description="DIY or home improvement query, e.g. 'шуруповерт' or 'ламинат'."
        ),
    ],
    page: Annotated[int, Field(default=1, ge=1, le=30, description="1-based page number.")] = 1,
    limit: Annotated[int, Field(default=12, ge=1, le=30, description="Maximum items to return from this page.")] = 12,
    ctx: Context | None = None,
) -> MaxidomSearchResponse:
    """Search Maxidom (www.maxidom.ru) DIY & home improvement catalog over anonymous HTTPS.

    Returns everyday price_rub with explicit selling unit (price_unit: 'шт.', 'уп.', 'м²', 'м.п.'),
    optional struck-through old_price_rub (ignoring hidden '0 ₽' placeholders), stock status, and
    short tile specs. Missing or out-of-stock prices are None — never 0; Maxidom card discounts are
    never mixed into price_rub. Zero matches returns healthy=True with an info:no_results note.

    Full field list and error codes: `guide://maxidom/maxidom_search`.
    """
    _ = ctx
    return await _run_search(query, page=page, limit=limit, use_cache=True)


@mcp.tool(
    name="maxidom_card",
    title="Maxidom Product Card",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def maxidom_card(
    product_id_or_url: Annotated[
        str,
        Field(
            min_length=1,
            max_length=400,
            description="Maxidom numeric product code (e.g. '1001604252') or https://www.maxidom.ru/catalog/<section>/<code>/ URL.",
        ),
    ],
    ctx: Context | None = None,
) -> MaxidomCardResponse:
    """Fetch full product card detail from Maxidom (www.maxidom.ru): price, unit, stock, MPN, and specs.

    Rejects foreign hosts, non-standard ports, and malformed URLs before any request is sent.
    price_rub is None when unavailable or absent — never 0. Product titles and specs are untrusted text.

    Full field list and error codes: `guide://maxidom/maxidom_card`.
    """
    _ = ctx
    return await _run_card(product_id_or_url, use_cache=True)


# END_BLOCK_TOOLS


# START_BLOCK_SELFCHECK
async def maxidom_selfcheck(ctx: Context | None = None) -> MaxidomSelfcheckResponse:
    """Probe Maxidom search and chained card directly (bypassing cache) and return a tri-state verdict."""
    _ = ctx
    log_event("maxidom_selfcheck.start")
    checks: dict[str, MaxidomSelfcheckEntry] = {}
    probe_id: str | None = None

    try:
        search = await _run_search(_settings.selfcheck_query, page=1, limit=5, use_cache=False)
        priced = [item for item in search.items if item.price_rub is not None]
        reason = R.price_gate(len(search.items), len(priced))
        healthy = bool(search.items) and bool(priced) and search.meta.healthy
        notes: list[str] = []
        if not healthy:
            if not search.items or not priced:
                notes.append("search parsed but produced no priced items")
            else:
                notes.extend(R.health_warnings(search.meta.warnings) or ["search reported unhealthy metadata"])
        checks["search"] = MaxidomSelfcheckEntry.model_validate(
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
        checks["search"] = MaxidomSelfcheckEntry.model_validate({**err_entry, "detail": _redact(str(exc))[:200]})

    if probe_id:
        try:
            card = await _run_card(probe_id, use_cache=False)
            healthy = bool(card.title) and (card.price_rub is not None or card.in_stock is False) and card.meta.healthy
            notes = [] if healthy else (R.health_warnings(card.meta.warnings) or ["card missing title or price"])
            checks["card"] = MaxidomSelfcheckEntry(
                state="healthy" if healthy else "drift",
                detail=f"code={card.product_id} title={card.title[:35]!r} price={card.price_rub} unit={card.price_unit!r} specs={len(card.specs)}",
                notes=notes,
            )
        except Exception as exc:
            err_entry = R.selfcheck_error_entry(exc, baseline=f"card:{probe_id}")
            checks["card"] = MaxidomSelfcheckEntry.model_validate({**err_entry, "detail": _redact(str(exc))[:200]})
    else:
        checks["card"] = MaxidomSelfcheckEntry.model_validate(
            {
                "state": "inconclusive",
                "detail": "skipped: search returned no product code to probe",
                "notes": ["card probe depends on a live code from search"],
                "reason": "skipped",
            }
        )

    states = {entry.state for entry in checks.values()}
    status = "drift_detected" if "drift" in states else ("success" if states == {"healthy"} else "inconclusive")
    try:
        tool_count = len(await mcp.list_tools())
    except Exception:
        tool_count = 0

    log_event("maxidom_selfcheck.done", status=status, checks=len(checks))
    return MaxidomSelfcheckResponse(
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
