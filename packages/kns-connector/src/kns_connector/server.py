"""KNS (kns.ru) MCP connector.

KNS is a Moscow PC hardware & office equipment discounter serving UTF-8 HTML
anonymously over plain HTTPS — no credentials, no TLS impersonation, no Chrome.
Verified live 2026-12-03 on ``https://www.kns.ru/``.

Endpoints used:
  - ``GET /search.aspx?s_word=...(&pgn=N)`` — text search. KNS either answers
    200 directly or issues a 301 canonical redirect to ``/catalog/...`` (category
    filter listing, paginated via ``/pageN/``) or ``/product/<slug>/`` (exact
    single-product match). Redirects are followed at most once and strictly on
    ``www.kns.ru`` / ``kns.ru``.
  - ``GET /product/<slug>/`` — product card with schema.org microdata, VAT note,
    club price, availability, pickup/delivery timing, and rating breakdown.

Data-truth invariants:
  - ``price_rub`` is always the everyday retail price (including VAT as shown by
    KNS) or ``None`` when absent — never ``0``.
  - ``club_price_rub`` («Клубная цена») is conditional and stays separate.
  - Zero-result pages render unrelated ``spec_offers`` inside ``#glist``; the
    parser checks the empty banner / ``data-totalrecords="0"`` and drops them.
  - Only validated responses enter the in-process TTL cache (R-CACHE-VALIDATED).

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC. Use
``log_event`` (stderr).
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose read-only KNS product search, product cards, and CLI selfcheck over anonymous HTTPS.
# SCOPE: Paced bounded HTTP reads, strict same-host redirect and slug validation, validated caching.
# DEPENDS: FastMCP; httpx; mcp_core transport/cache/errors/kit/resilience/resources; parser; models_output; settings.
# LINKS: M-KNS; M-KNS-PARSER; M-HTTP-TIER; R-NO-FABRICATION; R-INPUT-TRUST; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; R-NO-MCP-LOGGING; R-STDOUT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _fetch_card_html: Bounded retried GET for canonical KNS product pages with validated caching.
# _fetch_search_page: Bounded GET for /search.aspx with single strict same-host redirect resolution.
# _guard_search_status: Map captcha/empty/drift parse statuses to typed ToolErrors.
# _refused_price_warnings: Surface ambiguous price text refused by coerce_price.
# kns_search: Search KNS catalog with pagination and transparent single-product redirect handling.
# kns_card: Fetch one KNS product card by validated slug or kns.ru product URL.
# kns_selfcheck: CLI-only tri-state drift canary chaining search into card.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import datetime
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
from mcp_core.kit import url_on_hosts
from mcp_core.logging import log_event
from mcp_core.output_schema import apply_compact_output_schemas
from mcp_core.redact import redact_error_text as _redact
from mcp_core.resources import register_reference_resources
from mcp_core.transport import (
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

from kns_connector import parser
from kns_connector.models_output import (
    KnsCardResponse,
    KnsProduct,
    KnsSearchResponse,
    KnsSelfcheckEntry,
    KnsSelfcheckResponse,
    MetaOut,
)
from kns_connector.settings import get_settings

_settings = get_settings()

SERVER_VERSION = "2.12.0"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

SITE_BASE = parser.SITE_BASE

HEADERS = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9",
    "Referer": f"{SITE_BASE}/",
}

mcp = FastMCP(
    name="kns-connector",
    version=SERVER_VERSION,
    instructions=(
        "Every tool's full field list and error codes are MCP resources (`guide://<source>/<tool>`); "
        "all error codes together are `marketplace://errors`."
    ),
)

_limiter = RateLimiter(min_gap_s=_settings.min_gap)
_cache: TTLCache[tuple[str, str, str]] = TTLCache(ttl_s=_settings.cache_ttl, max_entries=128)
_BYPASS_CACHE: ContextVar[bool] = ContextVar("_kns_bypass_cache", default=False)


def _proxy() -> str | None:
    return (_settings.proxy.get_secret_value() or "").strip() or proxy_from_env("KNS_PROXY")


# START_BLOCK_HTTP_FETCH


async def _get_with_location(
    client: httpx.AsyncClient,
    url: str,
) -> tuple[int, str, str]:
    """GET ``url`` without following redirects, returning ``(status, text, location)``."""
    attempt = 0
    last_exc: Exception | None = None
    last_result: tuple[int, str, str] | None = None
    while attempt <= _settings.net_retries:
        await _limiter.wait()
        try:
            request = client.build_request("GET", url, headers=HEADERS)
            response = await client.send(request, stream=True)
            try:
                limit = (
                    min(_settings.max_body_bytes, 64_000) if response.status_code >= 400 else _settings.max_body_bytes
                )
                text = await read_capped_text(response, limit)
                location = response.headers.get("location") or ""
                result = (response.status_code, text, location)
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


def _classify_http_status(status: int, html: str, label: str) -> None:
    """Turn non-200 or empty HTTP responses into typed ConnectorErrors."""
    if status == 429:
        raise_tool_error(RateLimitedError("kns"))
    if status == 404:
        raise_tool_error(NotFoundError(f"{label}: page not found", provider="kns"))
    if status >= 500:
        raise_tool_error(TransportDownError(f"{label}: upstream HTTP {status}", provider="kns", status_code=status))
    if status != 200:
        raise_tool_error(TransportDownError(f"{label}: unexpected HTTP {status}", provider="kns", status_code=status))
    if not html.strip():
        raise_tool_error(TransportDownError(f"{label}: empty response body", provider="kns"))


def _cacheable_entry(entry: tuple[str, str, str], label: str, *, page: int = 1) -> bool:
    """Admit only parser-validated, healthy pages to the in-process TTL cache (R-CACHE-VALIDATED)."""
    final_url, kind, html = entry
    try:
        if kind == "card_html":
            parsed = parser.parse_card(html)
            if parsed["status"] != parser.ParseStatus.OK or not parsed.get("title"):
                return False
            if parsed.get("in_stock") is not False and parsed.get("price_rub") is None:
                return False
            warnings = _refused_price_warnings([parsed]) + R.validate_offer(parsed, require_title=True)
            return not R.health_warnings(warnings)
        parsed = parser.parse_search(html, page=page)
        if parsed["status"] not in (parser.ParseStatus.OK, parser.ParseStatus.EMPTY):
            return False
        items = parsed.get("items") or []
        if not items:
            return bool(final_url)
        if all(not (it.get("title") or it.get("price_rub")) for it in items):
            return False
        warnings = R.validate_items(items, require_title=True, absent_price="no_prices_on_page")
        warnings.extend(_refused_price_warnings(items))
        return bool(final_url) and not R.health_warnings(warnings)
    except Exception:
        return False


async def _fetch_card_html(url: str, label: str) -> str:
    """GET a KNS product card page with bounded retries and validated caching."""

    async def fetch() -> tuple[str, str, str]:
        log_event(f"{label}: {url}", level=logging.DEBUG, logger_name=__name__)
        client = build_client(timeout_s=_settings.timeout, headers=HEADERS, proxy=_proxy())
        async with client:
            try:
                status, html = await get_text_with_retries(
                    client,
                    url,
                    max_bytes=_settings.max_body_bytes,
                    retries=_settings.net_retries,
                    backoff_s=_settings.net_backoff_s,
                    limiter=_limiter,
                    error_body_max_bytes=64_000,
                )
            except httpx.TimeoutException as exc:
                detail = _redact(str(exc)).strip() or "(no message)"
                raise_tool_error(UpstreamTimeoutError(f"{label}: {type(exc).__name__}: {detail}", provider="kns"))
                raise AssertionError("unreachable") from exc  # pragma: no cover
            except (httpx.TransportError, BodyTooLargeError) as exc:
                detail = _redact(str(exc)).strip() or "(no message)"
                raise_tool_error(TransportDownError(f"{label}: {type(exc).__name__}: {detail}", provider="kns"))
                raise AssertionError("unreachable") from exc  # pragma: no cover
        _classify_http_status(status, html, label)
        return url, "card_html", html

    if _BYPASS_CACHE.get():
        _resolved, _kind, html = await fetch()
        return html
    _resolved, _kind, html = await _cache.get_or_fetch(
        f"card:{url}", fetch, cache_if=lambda entry: _cacheable_entry(entry, label)
    )
    return html


async def _fetch_search_page(query: str, page: int) -> tuple[str, str, str]:
    """Fetch KNS search HTML, resolving at most one strict same-host 301/302 redirect."""
    params = {"s_word": query}
    if page > 1:
        params["pgn"] = str(page)
    start_url = f"{SITE_BASE}/search.aspx?{urllib.parse.urlencode(params)}"
    cache_key = f"search:{query.lower()}:p{page}"

    async def fetch() -> tuple[str, str, str]:
        log_event("kns_search.fetch", level=logging.DEBUG, logger_name=__name__, url=start_url)
        client = build_client(timeout_s=_settings.timeout, headers=HEADERS, proxy=_proxy())
        async with client:
            try:
                status, html, location = await _get_with_location(client, start_url)
                if status in (301, 302) and location:
                    target = urllib.parse.urljoin(f"{SITE_BASE}/", location)
                    if not url_on_hosts(target, parser.ALLOWED_HOSTS):
                        raise_tool_error(
                            TransportDownError(
                                f"kns_search: refused off-host redirect to {_redact(target)}",
                                provider="kns",
                                status_code=status,
                            )
                        )
                    target_path = urllib.parse.urlsplit(target).path
                    if target_path.startswith("/product/"):
                        if page > 1:
                            return target, "card_redirect_past_end", ""
                        status2, html2 = await get_text_with_retries(
                            client,
                            target,
                            max_bytes=_settings.max_body_bytes,
                            retries=_settings.net_retries,
                            backoff_s=_settings.net_backoff_s,
                            limiter=_limiter,
                        )
                        _classify_http_status(status2, html2, "kns_search")
                        return target, "card_html", html2
                    if target_path.startswith("/catalog/"):
                        paged_url = parser.catalog_page_url(target, page)
                        status2, html2 = await get_text_with_retries(
                            client,
                            paged_url,
                            max_bytes=_settings.max_body_bytes,
                            retries=_settings.net_retries,
                            backoff_s=_settings.net_backoff_s,
                            limiter=_limiter,
                        )
                        _classify_http_status(status2, html2, "kns_search")
                        return paged_url, "catalog_redirect", html2
                    raise_tool_error(
                        TransportDownError(
                            f"kns_search: unexpected redirect target {_redact(target_path)}",
                            provider="kns",
                            status_code=status,
                        )
                    )
            except ToolError:
                raise
            except httpx.TimeoutException as exc:
                detail = _redact(str(exc)).strip() or "(no message)"
                raise_tool_error(UpstreamTimeoutError(f"kns_search: {type(exc).__name__}: {detail}", provider="kns"))
                raise AssertionError("unreachable") from exc  # pragma: no cover
            except (httpx.TransportError, BodyTooLargeError) as exc:
                detail = _redact(str(exc)).strip() or "(no message)"
                raise_tool_error(TransportDownError(f"kns_search: {type(exc).__name__}: {detail}", provider="kns"))
                raise AssertionError("unreachable") from exc  # pragma: no cover

        _classify_http_status(status, html, "kns_search")
        return start_url, "search_html", html

    if _BYPASS_CACHE.get():
        return await fetch()
    return await _cache.get_or_fetch(
        cache_key,
        fetch,
        cache_if=lambda entry: entry[1] == "card_redirect_past_end" or _cacheable_entry(entry, "kns_search", page=page),
    )


# END_BLOCK_HTTP_FETCH
# START_BLOCK_VALIDATION


def _guard_parse_status(status: str, label: str) -> None:
    if status == parser.ParseStatus.CAPTCHA:
        raise_tool_error(RateLimitedError("kns", retry_after_s=120.0))
    if status in (parser.ParseStatus.NO_PRODUCTS_FOUND, parser.ParseStatus.EMPTY_CARD):
        raise_tool_error(
            ParserDriftError(
                f"{label}: expected KNS product markup was absent — upstream HTML structure may have changed",
                provider="kns",
            )
        )


def _refused_price_warnings(rows: list[dict[str, Any]]) -> list[str]:
    out: list[str] = []
    for role, key in (
        ("everyday price", "price_text"),
        ("club price", "club_price_text"),
        ("struck-through reference price", "old_price_text"),
    ):
        refused = [str(row[key]) for row in rows if row.get(key)]
        if refused:
            out.append(
                f"price_unparseable: {len(refused)}/{len(rows)} items affected "
                f"(the {role} did not parse to a number, e.g. {refused[0]!r})"
            )
    return out


def _to_product(raw: dict[str, Any]) -> KnsProduct:
    return KnsProduct(
        product_id=str(raw.get("product_id") or ""),
        slug=str(raw.get("slug") or ""),
        title=str(raw.get("title") or ""),
        spec_summary=str(raw.get("spec_summary") or ""),
        price_rub=raw.get("price_rub"),
        club_price_rub=raw.get("club_price_rub"),
        old_price_rub=raw.get("old_price_rub"),
        discount_percent=raw.get("discount_percent"),
        in_stock=raw.get("in_stock"),
        availability=str(raw.get("availability") or ""),
        rating=raw.get("rating"),
        review_count=raw.get("review_count"),
        url=str(raw.get("url") or ""),
        image=str(raw.get("image") or ""),
    )


# END_BLOCK_VALIDATION
# START_BLOCK_TOOLS


@mcp.tool(
    name="kns_search",
    annotations=ToolAnnotations(
        title="KNS Product Search",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def kns_search(
    query: Annotated[
        str,
        Field(
            min_length=2,
            max_length=200,
            description="Search query (model, part number, or Russian term), e.g. 'i5-14600K' or 'B850'.",
        ),
    ],
    page: Annotated[int, Field(default=1, ge=1, le=20, description="1-based result page number.")] = 1,
    limit: Annotated[int, Field(default=20, ge=1, le=32, description="Maximum products to return from the page.")] = 20,
    ctx: Context | None = None,
) -> KnsSearchResponse:
    """Search KNS (kns.ru), a Moscow PC hardware and electronics discounter.

    Returns products with everyday retail price (`price_rub`, including VAT as
    shown on KNS), conditional club price (`club_price_rub`, «Клубная цена»),
    struck-through reference (`old_price_rub`), and stock status. Quote
    `price_rub` for everyday comparisons; never promote `club_price_rub` or
    `old_price_rub`.

    Exact-SKU queries (e.g. 'Ryzen 7 9700X') may redirect on KNS straight to a
    product card; `kns_search` resolves that single same-host redirect and
    returns the matched product cleanly.

    price_rub is None when absent — never 0; zero results is NOT an error and
    returns an empty healthy answer with `info:no_results` in meta.warnings.

    Full field list and error codes: `guide://kns/kns_search`.
    """
    text = (query or "").strip()
    if len(text) < 2:
        raise_tool_error(BadRequestError("query must be at least 2 characters"))

    log_event("kns_search.start", query=text, page=page, limit=limit)
    try:
        resolved_url, extraction, html = await _fetch_search_page(text, page)
        if extraction == "card_redirect_past_end":
            return KnsSearchResponse(
                query=text,
                page=page,
                page_count=1,
                total_available=1,
                has_next_page=False,
                returned=0,
                resolved_url=resolved_url,
                items=[],
                meta=MetaOut(
                    source="kns_search",
                    healthy=True,
                    warnings=[
                        f"info:no_results: KNS redirected {text!r} to a single product card (only page 1 exists)"
                    ],
                    extraction="card_html",
                ),
            )

        warnings: list[str] = []
        if extraction == "card_html":
            card = parser.parse_card(html)
            _guard_parse_status(card["status"], "kns_search")
            if not card.get("title"):
                raise_tool_error(ParserDriftError("kns_search: redirected product card had no title", provider="kns"))
            raw_items = [card]
            items = [_to_product(card)]
            total: int | None = 1
            page_count: int | None = 1
            has_next = False
            warnings.append(f"info:redirected_to_product: KNS redirected {text!r} directly to {resolved_url}")
        else:
            parsed = parser.parse_search(html, page=page)
            _guard_parse_status(parsed["status"], "kns_search")
            raw_all: list[dict[str, Any]] = list(parsed.get("items") or [])
            if raw_all and all(not (it.get("title") or it.get("price_rub")) for it in raw_all):
                raise_tool_error(
                    ParserDriftError(
                        f"kns_search: {len(raw_all)} items arrived without any title or price — markup drifted",
                        provider="kns",
                    )
                )
            items = []
            raw_items = []
            seen_keys: set[str] = set()
            for raw in raw_all:
                if len(items) >= limit:
                    break
                prod = _to_product(raw)
                dedupe_key = prod.product_id or prod.slug
                if dedupe_key:
                    if dedupe_key in seen_keys:
                        continue
                    seen_keys.add(dedupe_key)
                items.append(prod)
                raw_items.append(raw)
            total = parsed.get("total")
            page_count = parsed.get("page_count")
            has_next = bool(parsed.get("has_next_page"))
            if parsed["status"] == parser.ParseStatus.EMPTY:
                warnings.append(f"info:no_results: KNS found no products for {text!r}")

        if items:
            if extraction == "card_html" and len(items) == 1:
                raw_card = raw_items[0]
                if raw_card.get("price_rub") is None and not raw_card.get("price_text"):
                    if raw_card.get("in_stock") is False:
                        warnings.append(
                            "info:out_of_stock_no_price: redirected product card is out of stock with no listed everyday price"
                        )
                    else:
                        warnings.append("no_price: no usable everyday price on the redirected card")
                warnings.extend(_refused_price_warnings(raw_items))
                warnings.extend(R.validate_offer(raw_card, require_title=True))
            else:
                warnings.extend(
                    R.validate_items(
                        [p.model_dump() for p in items], require_title=True, absent_price="no_prices_on_page"
                    )
                )
                warnings.extend(_refused_price_warnings(raw_items))

        log_event("kns_search.done", query=text, returned=len(items), total=total, extraction=extraction)
        return KnsSearchResponse(
            query=text,
            page=page,
            page_count=page_count,
            total_available=total,
            has_next_page=has_next,
            returned=len(items),
            resolved_url=resolved_url,
            items=items,
            meta=MetaOut(
                source="kns_search",
                healthy=not R.health_warnings(warnings),
                warnings=warnings,
                extraction=extraction,
            ),
        )
    except ToolError:
        raise
    except Exception as exc:
        log_event("kns_search.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"kns_search failed: {exc}"), provider="kns")


@mcp.tool(
    name="kns_card",
    annotations=ToolAnnotations(
        title="KNS Product Card",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def kns_card(
    slug_or_url: Annotated[
        str,
        Field(
            min_length=1,
            max_length=300,
            description=(
                "KNS product slug (e.g. 'processor-intel-core-i5-14600kf-oem') or full URL on "
                "https://www.kns.ru/product/<slug>/ — take it from kns_search results."
            ),
        ),
    ],
    ctx: Context | None = None,
) -> KnsCardResponse:
    """Fetch full detail for one KNS product: retail/club prices, VAT note, stock, delivery, ratings.

    Read-only anonymous HTTPS read of ``https://www.kns.ru/product/<slug>/``.
    Input is strictly shape- and host-validated before any network request.

    price_rub is the everyday retail price (None when absent — never 0);
    club_price_rub («Клубная цена») is conditional and stays separate.

    Full field list and error codes: `guide://kns/kns_card`.
    """
    slug = parser.extract_slug(slug_or_url)
    if not slug:
        raise_tool_error(
            BadRequestError(
                f"invalid slug_or_url {slug_or_url!r}: expected a KNS product slug or https://www.kns.ru/product/<slug>/ URL"
            )
        )

    url = parser.card_url(slug)
    log_event("kns_card.start", slug=slug)
    try:
        html = await _fetch_card_html(url, "kns_card")
        parsed = parser.parse_card(html, slug=slug)
        _guard_parse_status(parsed["status"], "kns_card")
        if not parsed.get("title"):
            raise_tool_error(ParserDriftError(f"kns_card: no product title found for slug={slug!r}", provider="kns"))

        warnings: list[str] = []
        if parsed.get("price_rub") is None and not parsed.get("price_text"):
            if parsed.get("in_stock") is False:
                warnings.append("info:out_of_stock_no_price: item is out of stock with no listed everyday price")
            else:
                warnings.append("no_price: no usable everyday price on the card (item may be unavailable)")
        warnings.extend(_refused_price_warnings([parsed]))
        warnings.extend(R.validate_offer(parsed, require_title=True))

        log_event("kns_card.done", slug=slug, price=parsed.get("price_rub"), warnings=len(warnings))
        return KnsCardResponse(
            product_id=str(parsed.get("product_id") or ""),
            slug=str(parsed.get("slug") or slug),
            title=str(parsed.get("title") or ""),
            brand=str(parsed.get("brand") or ""),
            spec_summary=str(parsed.get("spec_summary") or ""),
            description=str(parsed.get("description") or ""),
            price_rub=parsed.get("price_rub"),
            club_price_rub=parsed.get("club_price_rub"),
            old_price_rub=parsed.get("old_price_rub"),
            discount_percent=parsed.get("discount_percent"),
            vat_note=str(parsed.get("vat_note") or ""),
            in_stock=parsed.get("in_stock"),
            availability=str(parsed.get("availability") or ""),
            pickup_info=str(parsed.get("pickup_info") or ""),
            delivery_info=str(parsed.get("delivery_info") or ""),
            rating=parsed.get("rating"),
            review_count=parsed.get("review_count"),
            url=str(parsed.get("url") or url),
            image=str(parsed.get("image") or ""),
            meta=MetaOut(
                source="kns_card",
                healthy=not R.health_warnings(warnings),
                warnings=warnings,
                extraction="card_html",
            ),
        )
    except ToolError:
        raise
    except Exception as exc:
        log_event("kns_card.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"kns_card failed: {exc}"), provider="kns")


# END_BLOCK_TOOLS
# START_BLOCK_SELFCHECK


# CLI-only drift canary: ``marketplace-mcp doctor`` imports and calls kns_selfcheck()
# directly. Deliberately NOT registered as an MCP tool.
async def kns_selfcheck(ctx: Context | None = None) -> KnsSelfcheckResponse:
    """Probe KNS search and card HTML parsing and return a tri-state verdict."""
    log_event("kns_selfcheck.start")
    checks: dict[str, KnsSelfcheckEntry] = {}
    probe_slug: str | None = None

    token = _BYPASS_CACHE.set(True)
    try:
        try:
            search = await kns_search(query=_settings.selfcheck_query, page=1, limit=5, ctx=None)
            priced = [item for item in search.items if item.price_rub is not None]
            reason = R.price_gate(len(search.items), len(priced))
            if reason is None and not search.items:
                reason = "empty_search"
            elif reason is None and not search.meta.healthy:
                reason = "unhealthy"
            healthy = bool(search.items) and bool(priced) and search.meta.healthy
            notes = [] if healthy else (list(search.meta.warnings) or ["search parsed but produced no priced items"])
            checks["search"] = KnsSelfcheckEntry.model_validate(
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
            for item in search.items:
                if item.slug and item.price_rub is not None:
                    probe_slug = item.slug
                    break
            if not probe_slug:
                for item in search.items:
                    if item.slug:
                        probe_slug = item.slug
                        break
        except Exception as exc:
            err_entry = R.selfcheck_error_entry(exc, baseline=_settings.selfcheck_query)
            err_entry["detail"] = _redact(str(exc))[:200]
            checks["search"] = KnsSelfcheckEntry.model_validate(err_entry)

        if probe_slug:
            try:
                card = await kns_card(slug_or_url=probe_slug, ctx=None)
                healthy = bool(card.title) and card.price_rub is not None and card.meta.healthy
                notes = (
                    [] if healthy else (list(card.meta.warnings) or ["card parsed but lacked title or everyday price"])
                )
                checks["card"] = KnsSelfcheckEntry.model_validate(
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
                checks["card"] = KnsSelfcheckEntry.model_validate(err_entry)
        else:
            checks["card"] = KnsSelfcheckEntry.model_validate(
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

    log_event("kns_selfcheck.done", status=status, checks=len(checks))
    return KnsSelfcheckResponse(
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
