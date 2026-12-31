"""Baucenter (baucenter.ru) MCP connector.

Baucenter serves anonymous Next.js SSR HTML carrying ``__NEXT_DATA__`` on
``https://baucenter.ru/search/?query=<q>`` and ``/product/<slug>-<article>/``
(verified live 2026-12-04; DDoS-Guard dormant at polite pace). Search pages carry
live kopeck prices including dual DIY selling units (e.g. ``м²`` + ``упак.`` for
laminate, ``шт.`` + ``л`` for paint) while product SSR pages supply full
characteristics, dimensions and breadcrumbs.

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC.
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose read-only Baucenter DIY search, product cards, and CLI-only tri-state selfcheck over anonymous HTTPS.
# SCOPE: Paced HTTPS GET reads with host_cooldowns, validated TTL cache, and pure __NEXT_DATA__ parsing in parser.py.
# DEPENDS: FastMCP; httpx; mcp_core cache/errors/http/logging/output_schema/pacing/redact/resilience/resources/transport; parser; models_output; settings.
# LINKS: M-BAUCENTER; M-HTTP-TIER; M-PACING; M-CACHE; M-RESILIENCE; R-BAUCENTER-CONNECTOR; R-NO-FABRICATION; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _get_html_with_retries: Bounded, paced GET enforcing host_cooldowns, strict no-retry on 429, and byte caps.
# _classify_html_response: Map HTTP/WAF statuses onto typed ToolErrors and update pacer/cooldowns on 200.
# _search_warnings/_card_warnings: Compute health and info warnings (all-OOS stays healthy=True).
# _cacheable_search/_cacheable_card: Admit only healthy parsed payloads into TTL cache.
# _run_search/_run_card: Shared tool and uncached selfcheck execution paths.
# baucenter_search: MCP tool searching Baucenter's DIY catalog.
# baucenter_card: MCP tool reading one Baucenter card by article or URL (merging live price + card specs).
# baucenter_selfcheck: CLI-only tri-state drift canary chaining uncached search -> card; not an MCP tool.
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

from baucenter_connector import parser
from baucenter_connector.models_output import (
    BaucenterCardResponse,
    BaucenterProduct,
    BaucenterSearchResponse,
    BaucenterSelfcheckEntry,
    BaucenterSelfcheckResponse,
    BaucenterSpec,
    MetaOut,
)
from baucenter_connector.settings import get_settings

# START_BLOCK_RUNTIME_STATE
_settings = get_settings()

SERVER_VERSION = "3.1.2"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

FETCH_HOST = "baucenter.ru"
SEARCH_URL = f"{parser.SITE_BASE}/search/"
DEFAULT_429_COOLDOWN_S = 30.0

HEADERS = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9",
    "Referer": f"{parser.SITE_BASE}/",
}

mcp = FastMCP(
    name="baucenter-connector",
    version=SERVER_VERSION,
    instructions=(
        "Baucenter (baucenter.ru) DIY & building materials catalog: search and product cards. "
        "Every tool's full field list and error codes are MCP resources (`guide://<source>/<tool>`); "
        "all error codes together are `marketplace://errors`."
    ),
)

_min_gap = _settings.min_gap
_pacer = Pacer(_min_gap)
_cache: TTLCache[Any] = TTLCache(ttl_s=_settings.cache_ttl, max_entries=256)


def _proxy() -> str | None:
    return (_settings.proxy.get_secret_value() or "").strip() or proxy_from_env("BAUCENTER_PROXY")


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
    """GET SSR HTML with host_cooldowns fast-fail, pacing, byte cap, and strict no-retry on 429."""
    active = host_cooldowns().active(FETCH_HOST)
    if active is not None:
        raise_tool_error(RateLimitedError("baucenter", retry_after_s=active.remaining_s))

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
        raise_tool_error(UpstreamTimeoutError(f"{label}: {type(exc).__name__}: {detail}", provider="baucenter"))
    raise_tool_error(TransportDownError(f"{label}: {type(exc).__name__}: {detail}", provider="baucenter"))


def _record_success() -> None:
    _pacer.record_success()
    host_cooldowns().clear(FETCH_HOST)
    host_cooldowns().clear_source("baucenter")


def _classify_html_response(status: int, text: str, retry_after: float | None, label: str) -> str:
    if status == 429:
        delay = retry_after if (retry_after is not None and retry_after > 0) else DEFAULT_429_COOLDOWN_S
        _pacer.record_refusal()
        host_cooldowns().record(FETCH_HOST, delay, reason="rate_limited", status_code=429)
        raise_tool_error(RateLimitedError("baucenter", retry_after_s=delay))
    if status == 404:
        raise_tool_error(NotFoundError(f"{label}: resource not found (HTTP 404)", provider="baucenter"))
    if parser.looks_like_challenge(text) and status in (200, 401, 403, 418, 503):
        _pacer.record_refusal()
        raise_tool_error(
            ChallengeRequiredError(
                f"{label}: blocked by DDoS-Guard/WAF challenge (HTTP {status})",
                provider="baucenter",
                challenge_type="ddos_guard",
            )
        )
    if status != 200:
        if status in (401, 403, 418):
            _pacer.record_refusal()
        raise_tool_error(
            TransportDownError(f"{label}: upstream HTTP {status}", provider="baucenter", status_code=status)
        )
    if not text.strip():
        raise_tool_error(TransportDownError(f"{label}: empty response body", provider="baucenter", status_code=status))

    return text


async def _fetch_html(url: str, label: str) -> str:
    active = host_cooldowns().active_for_hosts(parser.PAGE_HOSTS, source="baucenter")
    if active is not None:
        raise_tool_error(RateLimitedError("baucenter", retry_after_s=active.remaining_s))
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
def _to_product(row: dict[str, Any]) -> BaucenterProduct:
    return BaucenterProduct(
        product_id=row["product_id"],
        internal_id=row["internal_id"],
        title=row["title"],
        brand=row["brand"],
        category=row["category"],
        price_rub=row["price_rub"],
        price_unit=row["price_unit"],
        old_price_rub=row["old_price_rub"],
        discount_percent=row["discount_percent"],
        secondary_price_rub=row["secondary_price_rub"],
        secondary_price_unit=row["secondary_price_unit"],
        club_price_rub=row["club_price_rub"],
        rating=row["rating"],
        review_count=row["review_count"],
        in_stock=row["in_stock"],
        available_type=row["available_type"],
        stock_qty=row["stock_qty"],
        url=row["url"],
        image=row["image"],
    )


def _search_warnings(search_page: Any, items: list[BaucenterProduct], query_text: str) -> list[str]:
    warnings: list[str] = []
    if not items:
        warnings.append(f"info:no_results: Baucenter found nothing for {query_text!r}")
        return warnings
    drift = R.shape_drift_warning(search_page, parser.SEARCH_REQUIRED_FAMILIES, source="baucenter_search")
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
        warnings.append("info:all_out_of_stock: every matching Baucenter item is currently unavailable")
    elif all(item.price_rub is None for item in in_stock_items):
        if all(item.club_price_rub is not None for item in in_stock_items):
            warnings.append("info:card_price_only: in-stock items carry only conditional club prices")
        else:
            warnings.append("no_prices_on_page: every in-stock item lacks a readable price — likely SSR drift")
    return warnings


def _card_warnings(parsed: dict[str, Any]) -> list[str]:
    warnings: list[str] = []
    card_only = (
        parsed["in_stock"] is not False and parsed["price_rub"] is None and parsed.get("club_price_rub") is not None
    )
    if parsed["in_stock"] is False:
        warnings.append("info:out_of_stock: product is currently unavailable on Baucenter (price_rub is null)")
    elif parsed["price_rub"] is None:
        if card_only:
            warnings.append("info:card_price_only: card carries only a conditional club price (price_rub is null)")
        else:
            warnings.append("no_price: in-stock product carries no readable price on Baucenter")
    offer_check = {**parsed, "price_rub": parsed["club_price_rub"]} if card_only else parsed
    warnings.extend(R.validate_offer(offer_check, require_title=True))
    return warnings


def _cacheable_search(html_text: Any, limit: int, *, page: int = 1) -> bool:
    if not isinstance(html_text, str):
        return False
    try:
        parsed = parser.parse_search_html(html_text)
        if page == 1 and not parsed["items"] and not parsed["honest_empty"]:
            return False
        items = [_to_product(row) for row in parsed["items"][:limit]]
        return not R.health_warnings(_search_warnings(parsed["search_page"], items, ""))
    except Exception:
        return False


def _cacheable_card(merged: Any) -> bool:
    if not isinstance(merged, dict) or merged.get("status") != "ok":
        return False
    return not R.health_warnings(_card_warnings(merged))


# END_BLOCK_VALIDATED_CACHE


# START_BLOCK_TOOLS
async def _run_search(query: str, *, page: int, limit: int, use_cache: bool) -> BaucenterSearchResponse:
    text = (query or "").strip()
    if len(text) < 2:
        raise_tool_error(BadRequestError("query must be at least 2 non-space characters"))

    params = f"query={urllib.parse.quote(text)}" + (f"&page={page}" if page > 1 else "")
    url = f"{SEARCH_URL}?{params}"
    cache_key = f"search:{text.lower()}:{page}:{limit}"
    log_event("baucenter_search.start", query=text[:60], page=page, limit=limit)
    try:
        cached = False
        if use_cache:
            hit = _cache.get(cache_key)
            if hit is not None:
                html_text, cached = hit, True
            else:
                html_text = await _cache.get_or_fetch(
                    cache_key,
                    lambda: _fetch_html(url, "baucenter_search"),
                    cache_if=lambda raw: _cacheable_search(raw, limit, page=page),
                )
        else:
            html_text = await _fetch_html(url, "baucenter_search")

        try:
            parsed = parser.parse_search_html(html_text)
        except ValueError as exc:
            if use_cache:
                _cache.invalidate(cache_key)
            raise_tool_error(ParserDriftError(f"baucenter_search: {exc}", provider="baucenter"))
            raise AssertionError("unreachable") from exc  # pragma: no cover

        total = parsed["total_available"]
        if page == 1 and not parsed["items"] and not parsed["honest_empty"]:
            if use_cache:
                _cache.invalidate(cache_key)
            raise_tool_error(
                ParserDriftError(
                    f"baucenter_search: page 1 returned 0 items while upstream reported count={total}",
                    provider="baucenter",
                )
            )
        if not cached:
            _record_success()

        items = [_to_product(row) for row in parsed["items"][:limit]]
        warnings = _search_warnings(parsed["search_page"], items, text)
        has_next = bool(items) and total is not None and ((page - 1) * 36 + len(items)) < total
        healthy = not R.health_warnings(warnings)
        log_event("baucenter_search.done", query=text[:60], returned=len(items), total=total, cached=cached)
        return BaucenterSearchResponse(
            query=text,
            page=page,
            total_available=total,
            has_next_page=has_next,
            returned=len(items),
            items=items,
            meta=MetaOut(
                source="baucenter_search",
                healthy=healthy,
                warnings=R.bound_warnings(warnings),
                cached=cached,
            ),
        )
    except ToolError:
        raise
    except Exception as exc:
        log_event("baucenter_search.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"baucenter_search failed: {exc}"), provider="baucenter")


async def _fetch_merged_card(article: str, supplied_path: str | None) -> dict[str, Any]:
    """Resolve live regional price/stock via article search, then enrich specs from the product card page."""
    search_url = f"{SEARCH_URL}?query={urllib.parse.quote(article)}"
    search_html = await _fetch_html(search_url, "baucenter_card")
    try:
        search_parsed = parser.parse_search_html(search_html)
    except ValueError as exc:
        raise_tool_error(ParserDriftError(f"baucenter_card: {exc}", provider="baucenter"))
        raise AssertionError("unreachable") from exc  # pragma: no cover

    live_row = next((row for row in search_parsed["items"] if row.get("product_id") == article), None)
    R.observe("article", search_parsed)
    card_path = supplied_path
    if card_path is None and live_row and live_row.get("url"):
        card_path = parser.strict_page_url_path(live_row["url"], parser.PAGE_HOSTS)
    if card_path is None:
        raise_tool_error(NotFoundError(f"baucenter_card: article {article} not found", provider="baucenter"))

    card_url = f"{parser.SITE_BASE}{card_path}"
    card_html = await _fetch_html(card_url, "baucenter_card")
    try:
        card_parsed = parser.parse_card_html(card_html, requested_article=article)
    except ValueError as exc:
        raise_tool_error(ParserDriftError(f"baucenter_card: {exc}", provider="baucenter"))
        raise AssertionError("unreachable") from exc  # pragma: no cover

    _record_success()
    if card_parsed.get("status") == "not_found":
        raise_tool_error(NotFoundError(f"baucenter_card: article {article} not found", provider="baucenter"))
    return parser.merge_card_with_live_search_row(card_parsed, live_row)


async def _run_card(article_or_url: str, *, use_cache: bool) -> BaucenterCardResponse:
    article, supplied_path = parser.extract_article_and_path(article_or_url)
    if not article:
        raise_tool_error(
            BadRequestError(
                f"invalid article_or_url {article_or_url!r}: expected numeric Baucenter article (5..12 digits) or "
                "https://baucenter.ru/product/<slug>-<article>/ URL"
            )
        )

    cache_key = f"card:{article}"
    log_event("baucenter_card.start", article=article)
    try:
        cached = False
        if use_cache:
            hit = _cache.get(cache_key)
            if isinstance(hit, dict):
                merged, cached = hit, True
            else:
                merged = await _cache.get_or_fetch(
                    cache_key,
                    lambda: _fetch_merged_card(article, supplied_path),
                    cache_if=_cacheable_card,
                )
        else:
            merged = await _fetch_merged_card(article, supplied_path)

        warnings = _card_warnings(merged)
        specs = [BaucenterSpec(**spec) for spec in merged.get("specs", [])]
        healthy = not R.health_warnings(warnings)
        log_event(
            "baucenter_card.done",
            article=article,
            price=merged["price_rub"],
            in_stock=merged["in_stock"],
            cached=cached,
        )
        return BaucenterCardResponse(
            product_id=merged["product_id"],
            internal_id=merged["internal_id"],
            title=merged["title"],
            brand=merged["brand"],
            price_rub=merged["price_rub"],
            price_unit=merged["price_unit"],
            old_price_rub=merged["old_price_rub"],
            discount_percent=merged["discount_percent"],
            secondary_price_rub=merged["secondary_price_rub"],
            secondary_price_unit=merged["secondary_price_unit"],
            club_price_rub=merged["club_price_rub"],
            rating=merged["rating"],
            review_count=merged["review_count"],
            in_stock=merged["in_stock"],
            available_type=merged["available_type"],
            stock_qty=merged["stock_qty"],
            weight_kg=merged["weight_kg"],
            dimensions_mm=merged["dimensions_mm"],
            category_path=merged["category_path"],
            description=merged["description"],
            specs=specs,
            url=merged["url"],
            image=merged["image"],
            meta=MetaOut(
                source="baucenter_card",
                healthy=healthy,
                warnings=R.bound_warnings(warnings),
                cached=cached,
            ),
        )
    except ToolError:
        raise
    except Exception as exc:
        log_event("baucenter_card.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"baucenter_card failed: {exc}"), provider="baucenter")


@mcp.tool(
    name="baucenter_search",
    title="Baucenter DIY Search",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def baucenter_search(
    query: Annotated[
        str,
        Field(
            min_length=2, max_length=200, description="DIY or building materials query, e.g. 'шуруповерт' or 'ламинат'."
        ),
    ],
    page: Annotated[int, Field(default=1, ge=1, le=30, description="1-based page number.")] = 1,
    limit: Annotated[int, Field(default=12, ge=1, le=36, description="Maximum items to return from this page.")] = 12,
    ctx: Context | None = None,
) -> BaucenterSearchResponse:
    """Search Baucenter (baucenter.ru) DIY & building materials catalog via Next.js SSR data.

    Returns everyday price_rub with explicit selling unit (price_unit: 'шт.', 'м²', 'упак.', 'л')
    plus separate secondary_price_rub / secondary_price_unit when Baucenter quotes both per-m² and
    per-pack (or per-bucket and per-liter). Missing or out-of-stock prices are None — never 0; bonus
    points are excluded. Zero matches returns healthy=True with an info:no_results note.

    Full field list and error codes: `guide://baucenter/baucenter_search`.
    """
    _ = ctx
    return await _run_search(query, page=page, limit=limit, use_cache=True)


@mcp.tool(
    name="baucenter_card",
    title="Baucenter Product Card",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def baucenter_card(
    article_or_url: Annotated[
        str,
        Field(
            min_length=1,
            max_length=400,
            description="Baucenter numeric article (e.g. '706000602' or '150000941') or https://baucenter.ru/product/...-<article>/ URL.",
        ),
    ],
    ctx: Context | None = None,
) -> BaucenterCardResponse:
    """Fetch full product detail from Baucenter (baucenter.ru): live dual-unit price, stock, and specs.

    Rejects foreign hosts, non-standard ports, and malformed URLs before any request is sent.
    Combines live regional pricing/availability with product specifications, dimensions and breadcrumbs.
    Missing or out-of-stock prices are None — never 0. Product descriptions and specs are untrusted text.

    Full field list and error codes: `guide://baucenter/baucenter_card`.
    """
    _ = ctx
    return await _run_card(article_or_url, use_cache=True)


# END_BLOCK_TOOLS


# START_BLOCK_SELFCHECK
async def baucenter_selfcheck(ctx: Context | None = None) -> BaucenterSelfcheckResponse:
    """Probe Baucenter search and chained card directly (bypassing cache) and return a tri-state verdict."""
    _ = ctx
    log_event("baucenter_selfcheck.start")
    checks: dict[str, BaucenterSelfcheckEntry] = {}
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
        checks["search"] = BaucenterSelfcheckEntry.model_validate(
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
        checks["search"] = BaucenterSelfcheckEntry.model_validate({**err_entry, "detail": _redact(str(exc))[:200]})

    if probe_id:
        try:
            card = await _run_card(probe_id, use_cache=False)
            healthy = bool(card.title) and (card.price_rub is not None or card.in_stock is False) and card.meta.healthy
            notes = [] if healthy else (R.health_warnings(card.meta.warnings) or ["card missing title or price"])
            checks["card"] = BaucenterSelfcheckEntry(
                state="healthy" if healthy else "drift",
                detail=f"article={card.product_id} title={card.title[:35]!r} price={card.price_rub} unit={card.price_unit!r} specs={len(card.specs)}",
                notes=notes,
            )
        except Exception as exc:
            err_entry = R.selfcheck_error_entry(exc, baseline=f"card:{probe_id}")
            checks["card"] = BaucenterSelfcheckEntry.model_validate({**err_entry, "detail": _redact(str(exc))[:200]})
    else:
        checks["card"] = BaucenterSelfcheckEntry.model_validate(
            {
                "state": "inconclusive",
                "detail": "skipped: search returned no article to probe",
                "notes": ["card probe depends on a live article from search"],
                "reason": "skipped",
            }
        )

    states = {entry.state for entry in checks.values()}
    status = "drift_detected" if "drift" in states else ("success" if states == {"healthy"} else "inconclusive")
    try:
        tool_count = len(await mcp.list_tools())
    except Exception:
        tool_count = 0

    log_event("baucenter_selfcheck.done", status=status, checks=len(checks))
    return BaucenterSelfcheckResponse(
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
