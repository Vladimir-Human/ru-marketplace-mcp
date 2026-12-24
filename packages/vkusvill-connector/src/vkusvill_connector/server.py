"""VkusVill (vkusvill.ru) MCP connector.

VkusVill is a Russian fresh-grocery retail chain serving server-rendered UTF-8
HTML anonymously over plain HTTPS — no credentials, no TLS impersonation, no
Chrome. Verified live 2026-12-03 on ``https://vkusvill.ru/``.

Endpoints used:
  - ``GET /search/?q=...(&PAGEN_1=N)`` — grocery catalog text search with
    pagination, displayed unit/package prices, weight/volume labels, and
    multi-buy/clearance promo badges.
  - ``GET /goods/<slug>/`` — product card with scoped price block, weight/unit
    metadata, schema.org/Product JSON-LD (KBJU nutrition, composition, shelf
    life, aggregate rating & review count).

Data-truth invariants:
  - ``price_rub`` is always the everyday single-unit price (per ``price_unit``)
    or ``None`` when absent — never ``0``.
  - Conditional multi-buy prices («Оранжевый ценник», e.g. ``При покупке от 2 шт``)
    stay in ``wholesale_price_rub``; conditional card/green prices stay in
    ``card_price_rub``; neither ever overwrites ``price_rub``.
  - Variable-weight pre-cut pieces keep their piece price in ``price_rub`` and
    per-kg rate in ``unit_price_rub``; per-100g deli pricing keeps
    ``price_unit="100 г"`` and is never disguised as a whole-package price.
  - Only validated, healthy responses enter the in-process TTL cache
    (R-CACHE-VALIDATED); ``vkusvill_selfcheck`` always bypasses cache.

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC. Use
``log_event`` (stderr).
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose read-only VkusVill grocery search, product cards, and CLI selfcheck over anonymous HTTPS.
# SCOPE: Paced bounded HTTP reads, strict slug/host validation, validated caching excluding wrong-product/stock conflicts, source cooldown hints, tri-state drift canary.
# DEPENDS: FastMCP; httpx; mcp_core transport/pacing/cache/errors/resilience/resources/output_schema/logging/redact; parser; models_output; settings.
# LINKS: M-VKUSVILL; M-VKUSVILL-PARSER; M-HTTP-TIER; M-PACING; R-VKUSVILL-CONNECTOR.isolation; R-NO-FABRICATION; R-INPUT-TRUST; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; R-NO-MCP-LOGGING; R-STDOUT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _classify_http_status: Map non-200 or empty HTTP responses to typed ConnectorErrors.
# _search_warnings: Build search health and info warnings (gating no_prices_on_page on in-stock items).
# _cacheable_html: Admit only parser-validated, healthy pages to the TTL cache (R-CACHE-VALIDATED).
# _fetch_html: Bounded retried GET with TimeoutException caught before TransportError.
# _guard_parse_status: Map captcha/empty/drift parse statuses to typed ToolErrors.
# _refused_price_warnings: Surface ambiguous displayed price text refused by coerce_price.
# vkusvill_search: Search VkusVill grocery catalog with pagination and separated price roles.
# vkusvill_card: Fetch one VkusVill product card by validated slug or vkusvill.ru product URL.
# vkusvill_selfcheck: CLI-only uncached tri-state drift canary chaining search into card.
# END_MODULE_MAP

from __future__ import annotations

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
from mcp_core.logging import log_event
from mcp_core.output_schema import apply_compact_output_schemas
from mcp_core.pacing import host_cooldowns
from mcp_core.redact import redact_error_text as _redact
from mcp_core.resources import register_reference_resources
from mcp_core.transport import (
    DEFAULT_USER_AGENT,
    BodyTooLargeError,
    RateLimiter,
    build_client,
    get_text_with_retries,
    proxy_from_env,
)
from pydantic import Field

from vkusvill_connector import parser
from vkusvill_connector.models_output import (
    MetaOut,
    VkusvillCardResponse,
    VkusvillProduct,
    VkusvillSearchResponse,
    VkusvillSelfcheckEntry,
    VkusvillSelfcheckResponse,
)
from vkusvill_connector.settings import get_settings

_settings = get_settings()

SERVER_VERSION = "3.1.2"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

SITE_BASE = parser.SITE_BASE

HEADERS = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9",
    "Referer": f"{SITE_BASE}/",
}

mcp = FastMCP(
    name="vkusvill-connector",
    version=SERVER_VERSION,
    instructions=(
        "Every tool's full field list and error codes are MCP resources (`guide://<source>/<tool>`); "
        "all error codes together are `marketplace://errors`."
    ),
)

_limiter = RateLimiter(min_gap_s=_settings.min_gap)
_cache: TTLCache[str] = TTLCache(ttl_s=_settings.cache_ttl, max_entries=128)
_BYPASS_CACHE: ContextVar[bool] = ContextVar("_vkusvill_bypass_cache", default=False)


def _proxy() -> str | None:
    return (_settings.proxy.get_secret_value() or "").strip() or proxy_from_env("VKUSVILL_PROXY")


# START_BLOCK_HTTP_FETCH


def _classify_http_status(status: int, html: str, label: str, *, url: str) -> None:
    """Turn non-200 or empty HTTP responses into typed ConnectorErrors."""
    if status == 429:
        # The shared transport has already recorded Retry-After for this host.
        active = host_cooldowns().active(urllib.parse.urlsplit(url).hostname or "")
        raise_tool_error(RateLimitedError("vkusvill", retry_after_s=active.remaining_s if active else None))
    if status == 404:
        raise_tool_error(NotFoundError(f"{label}: page not found on VkusVill", provider="vkusvill"))
    if status in (401, 403, 503) and parser.looks_like_captcha(html):
        raise_tool_error(
            ChallengeRequiredError(
                f"{label}: VkusVill returned an anti-bot challenge (HTTP {status})",
                provider="vkusvill",
            )
        )
    if status >= 500:
        raise_tool_error(
            TransportDownError(f"{label}: upstream HTTP {status}", provider="vkusvill", status_code=status)
        )
    if status != 200:
        raise_tool_error(
            TransportDownError(f"{label}: unexpected HTTP {status}", provider="vkusvill", status_code=status)
        )
    if not html.strip():
        raise_tool_error(TransportDownError(f"{label}: empty response body", provider="vkusvill"))


def _search_warnings(
    items: list[dict[str, Any]],
    raw_items: list[dict[str, Any]],
    *,
    is_empty: bool,
    query_text: str,
) -> list[str]:
    """Compute health and informational warnings for a VkusVill search response."""
    if is_empty:
        return [f"info:no_results: VkusVill found no products for {query_text!r}"]
    if not items:
        return []
    warnings: list[str] = list(R.validate_items(items, require_title=True))
    in_stock_items = [it for it in items if it.get("in_stock") is not False]
    if in_stock_items and all(it.get("price_rub") is None for it in in_stock_items):
        warnings.append("no_prices_on_page: every in-stock item lacks a readable everyday price — likely markup drift")
    elif not in_stock_items:
        warnings.append("info:all_out_of_stock: every matching item on this page is out of stock (price_rub is null)")
    warnings.extend(_refused_price_warnings(raw_items))
    return warnings


def _cacheable_html(html: str, *, kind: str, page: int = 1, slug: str = "") -> bool:
    """Admit only parser-validated, healthy pages to the in-process TTL cache (R-CACHE-VALIDATED)."""
    try:
        if kind == "card":
            parsed = parser.parse_card(html, slug=slug)
            if parsed["status"] != parser.ParseStatus.OK or not parsed.get("title"):
                return False
            if parsed.get("stock_conflict") or (
                parsed.get("in_stock") is not False and parsed.get("price_rub") is None
            ):
                return False
            warnings = _refused_price_warnings([parsed]) + R.validate_offer(parsed, require_title=True)
            return not R.health_warnings(warnings)
        parsed = parser.parse_search(html, page=page)
        if parsed["status"] not in (parser.ParseStatus.OK, parser.ParseStatus.EMPTY):
            return False
        items = parsed.get("items") or []
        if not items:
            return True
        if all(not (it.get("title") or it.get("price_rub")) for it in items):
            return False
        warnings = _search_warnings(items, items, is_empty=False, query_text="")
        return not R.health_warnings(warnings)
    except Exception:
        return False


async def _fetch_html(url: str, *, cache_key: str, kind: str, label: str, page: int = 1) -> str:
    """GET a VkusVill HTML page with bounded retries, timeout isolation, and validated caching."""

    async def fetch() -> str:
        log_event(f"[M-VKUSVILL][HTTP] {label} GET {url}", level=logging.DEBUG, logger_name=__name__)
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
                    retry_statuses=frozenset({502, 504}),
                )
            except RateLimitedError as exc:
                raise_tool_error(RateLimitedError("vkusvill", retry_after_s=exc.retry_after_s))
            except httpx.TimeoutException as exc:
                detail = _redact(str(exc)).strip() or "(timeout)"
                raise_tool_error(UpstreamTimeoutError(f"{label}: {type(exc).__name__}: {detail}", provider="vkusvill"))
                raise AssertionError("unreachable") from exc  # pragma: no cover
            except (httpx.TransportError, BodyTooLargeError) as exc:
                detail = _redact(str(exc)).strip() or "(no message)"
                raise_tool_error(TransportDownError(f"{label}: {type(exc).__name__}: {detail}", provider="vkusvill"))
                raise AssertionError("unreachable") from exc  # pragma: no cover
            _classify_http_status(status, html, label, url=url)
        return html

    if _BYPASS_CACHE.get():
        return await fetch()
    slug = (parser.extract_slug(url) or "") if kind == "card" else ""
    return await _cache.get_or_fetch(
        cache_key,
        fetch,
        cache_if=lambda html: _cacheable_html(html, kind=kind, page=page, slug=slug),
    )


# END_BLOCK_HTTP_FETCH
# START_BLOCK_VALIDATION


def _guard_parse_status(status: str, label: str) -> None:
    if status == parser.ParseStatus.CAPTCHA:
        raise_tool_error(
            ChallengeRequiredError(f"{label}: VkusVill returned a Qrator/anti-bot challenge page", provider="vkusvill")
        )
    if status == parser.ParseStatus.MISMATCHED_CARD:
        raise_tool_error(ParserDriftError(f"{label}: VkusVill returned a different product", provider="vkusvill"))
    if status in (parser.ParseStatus.NO_PRODUCTS_FOUND, parser.ParseStatus.EMPTY_CARD):
        raise_tool_error(
            ParserDriftError(
                f"{label}: expected VkusVill product markup was absent — upstream HTML structure may have changed",
                provider="vkusvill",
            )
        )


def _refused_price_warnings(rows: list[dict[str, Any]]) -> list[str]:
    out: list[str] = []
    for role, key in (
        ("everyday single-unit price", "price_text"),
        ("wholesale bulk price", "wholesale_price_text"),
        ("loyalty/card price", "card_price_text"),
        ("struck-through reference price", "old_price_text"),
    ):
        refused = [str(row[key]) for row in rows if row.get(key)]
        if refused:
            out.append(
                f"price_unparseable: {len(refused)}/{len(rows)} items affected "
                f"(the {role} did not parse to a number, e.g. {refused[0]!r})"
            )
    return out


def _to_product(raw: dict[str, Any]) -> VkusvillProduct:
    return VkusvillProduct(
        product_id=str(raw.get("product_id") or ""),
        slug=str(raw.get("slug") or ""),
        title=str(raw.get("title") or ""),
        price_rub=raw.get("price_rub"),
        wholesale_price_rub=raw.get("wholesale_price_rub"),
        wholesale_condition=str(raw.get("wholesale_condition") or ""),
        card_price_rub=raw.get("card_price_rub"),
        old_price_rub=raw.get("old_price_rub"),
        price_unit=str(raw.get("price_unit") or ""),
        unit_price_rub=raw.get("unit_price_rub"),
        unit_price_unit=str(raw.get("unit_price_unit") or ""),
        weight_text=str(raw.get("weight_text") or ""),
        weight_g=raw.get("weight_g"),
        volume_ml=raw.get("volume_ml"),
        is_weighted=bool(raw.get("is_weighted")),
        promo_notice=str(raw.get("promo_notice") or ""),
        labels=list(raw.get("labels") or []),
        in_stock=raw.get("in_stock"),
        rating=raw.get("rating"),
        url=str(raw.get("url") or ""),
        image=str(raw.get("image") or ""),
    )


# END_BLOCK_VALIDATION
# START_BLOCK_TOOLS


@mcp.tool(
    name="vkusvill_search",
    title="VkusVill Grocery Search",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def vkusvill_search(
    query: Annotated[
        str,
        Field(
            min_length=2,
            max_length=200,
            description="Grocery search query in Russian or brand name, e.g. 'молоко 3.2%' or 'кофе молотый'.",
        ),
    ],
    page: Annotated[int, Field(default=1, ge=1, le=20, description="1-based result page number (PAGEN_1).")] = 1,
    limit: Annotated[int, Field(default=20, ge=1, le=30, description="Maximum products to return from the page.")] = 20,
    ctx: Context | None = None,
) -> VkusvillSearchResponse:
    """Search VkusVill (vkusvill.ru) fresh groceries and supermarket catalog.

    Returns products with single-unit everyday retail price (`price_rub` per
    `price_unit`), conditional multi-buy price (`wholesale_price_rub`, «При
    покупке от N шт/кг»), conditional card/green price (`card_price_rub`),
    struck-through sale reference (`old_price_rub`), plus explicit weight/volume
    and normalized per-kg/per-l `unit_price_rub`. Quote `price_rub` for
    single-unit comparisons; never promote `wholesale_price_rub` or
    `card_price_rub`.

    price_rub is None when absent — never 0; zero results is NOT an error and
    returns an empty healthy answer with `info:no_results` in meta.warnings.

    Full field list and error codes: `guide://vkusvill/vkusvill_search`.
    """
    text = (query or "").strip()
    if len(text) < 2:
        raise_tool_error(BadRequestError("query must be at least 2 characters"))

    params: dict[str, str] = {"q": text}
    if page > 1:
        params["PAGEN_1"] = str(page)
    url = f"{SITE_BASE}/search/?{urllib.parse.urlencode(params)}"
    cache_key = f"search:{text.lower()}:p{page}"

    log_event("[M-VKUSVILL][SEARCH] start", query=text, page=page, limit=limit)
    try:
        html = await _fetch_html(url, cache_key=cache_key, kind="search", label="vkusvill_search", page=page)
        parsed = parser.parse_search(html, page=page)
        _guard_parse_status(parsed["status"], "vkusvill_search")

        raw_all: list[dict[str, Any]] = list(parsed.get("items") or [])
        if raw_all and all(not (it.get("title") or it.get("price_rub")) for it in raw_all):
            raise_tool_error(
                ParserDriftError(
                    f"vkusvill_search: {len(raw_all)} items arrived without any title or price — markup drifted",
                    provider="vkusvill",
                )
            )

        items: list[VkusvillProduct] = []
        raw_items: list[dict[str, Any]] = []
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

        warnings = _search_warnings(
            [p.model_dump() for p in items],
            raw_items,
            is_empty=(parsed["status"] == parser.ParseStatus.EMPTY),
            query_text=text,
        )
        healthy = not R.health_warnings(warnings)

        log_event("[M-VKUSVILL][SEARCH] done", query=text, returned=len(items), total=parsed.get("total"))
        return VkusvillSearchResponse(
            query=text,
            page=page,
            page_count=parsed.get("page_count"),
            total_available=parsed.get("total"),
            has_next_page=bool(parsed.get("has_next_page")),
            returned=len(items),
            items=items,
            meta=MetaOut(
                source="vkusvill_search",
                healthy=healthy,
                warnings=R.bound_warnings(warnings),
                extraction="search_html",
            ),
        )
    except ToolError:
        raise
    except Exception as exc:
        log_event("[M-VKUSVILL][SEARCH] error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"vkusvill_search failed: {exc}"), provider="vkusvill")


@mcp.tool(
    name="vkusvill_card",
    title="VkusVill Product Card",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def vkusvill_card(
    slug_or_url: Annotated[
        str,
        Field(
            min_length=1,
            max_length=300,
            description=(
                "VkusVill product slug ending in -<id> (e.g. 'moloko-3-49759') or full URL on "
                "https://vkusvill.ru/goods/<slug>/ — take it from vkusvill_search results."
            ),
        ),
    ],
    ctx: Context | None = None,
) -> VkusvillCardResponse:
    """Fetch full detail for one VkusVill product: prices, weight/unit rate, KBJU nutrition, composition, shelf life.

    Read-only anonymous HTTPS read of ``https://vkusvill.ru/goods/<slug>/``.
    Input is strictly shape- and host-validated before any network request.

    price_rub is the everyday single-unit price (None when absent — never 0);
    wholesale_price_rub (multi-buy orange tag) and card_price_rub stay separate.

    Full field list and error codes: `guide://vkusvill/vkusvill_card`.
    """
    slug = parser.extract_slug(slug_or_url)
    if not slug:
        raise_tool_error(
            BadRequestError(
                f"invalid slug_or_url {slug_or_url!r}: expected a VkusVill product slug (<name>-<id>) "
                "or https://vkusvill.ru/goods/<slug>/ URL"
            )
        )

    url = parser.card_url(slug)
    log_event("[M-VKUSVILL][CARD] start", slug=slug)
    try:
        html = await _fetch_html(url, cache_key=f"card:{slug}", kind="card", label="vkusvill_card")
        parsed = parser.parse_card(html, slug=slug)
        _guard_parse_status(parsed["status"], "vkusvill_card")
        if not parsed.get("title"):
            raise_tool_error(
                ParserDriftError(f"vkusvill_card: no product title found for slug={slug!r}", provider="vkusvill")
            )

        warnings: list[str] = []
        if parsed.get("in_stock") is False:
            warnings.append("info:out_of_stock: item is out of stock on VkusVill (price_rub is null)")
            if parsed.get("stock_conflict"):
                warnings.append("stock_conflict: purchase control says unavailable despite positive schema.org stock")
        elif parsed.get("price_rub") is None and not parsed.get("price_text"):
            warnings.append("no_price: no usable everyday single-unit price on the card")
        warnings.extend(_refused_price_warnings([parsed]))
        warnings.extend(R.validate_offer(parsed, require_title=True))
        healthy = not R.health_warnings(warnings)

        log_event("[M-VKUSVILL][CARD] done", slug=slug, price=parsed.get("price_rub"), warnings=len(warnings))
        return VkusvillCardResponse(
            product_id=str(parsed.get("product_id") or ""),
            slug=str(parsed.get("slug") or slug),
            title=str(parsed.get("title") or ""),
            brand=str(parsed.get("brand") or ""),
            category=str(parsed.get("category") or ""),
            description=str(parsed.get("description") or ""),
            price_rub=parsed.get("price_rub"),
            wholesale_price_rub=parsed.get("wholesale_price_rub"),
            wholesale_condition=str(parsed.get("wholesale_condition") or ""),
            card_price_rub=parsed.get("card_price_rub"),
            old_price_rub=parsed.get("old_price_rub"),
            price_unit=str(parsed.get("price_unit") or ""),
            unit_price_rub=parsed.get("unit_price_rub"),
            unit_price_unit=str(parsed.get("unit_price_unit") or ""),
            weight_text=str(parsed.get("weight_text") or ""),
            weight_g=parsed.get("weight_g"),
            volume_ml=parsed.get("volume_ml"),
            is_weighted=bool(parsed.get("is_weighted")),
            promo_notice=str(parsed.get("promo_notice") or ""),
            in_stock=parsed.get("in_stock"),
            availability=str(parsed.get("availability") or ""),
            rating=parsed.get("rating"),
            review_count=parsed.get("review_count"),
            composition=str(parsed.get("composition") or ""),
            shelf_life=str(parsed.get("shelf_life") or ""),
            storage_conditions=str(parsed.get("storage_conditions") or ""),
            kcal_100g=parsed.get("kcal_100g"),
            proteins_100g=parsed.get("proteins_100g"),
            fats_100g=parsed.get("fats_100g"),
            carbs_100g=parsed.get("carbs_100g"),
            url=str(parsed.get("url") or url),
            image=str(parsed.get("image") or ""),
            meta=MetaOut(
                source="vkusvill_card",
                healthy=healthy,
                warnings=R.bound_warnings(warnings),
                extraction="card_html",
            ),
        )
    except ToolError:
        raise
    except Exception as exc:
        log_event("[M-VKUSVILL][CARD] error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"vkusvill_card failed: {exc}"), provider="vkusvill")


# END_BLOCK_TOOLS
# START_BLOCK_SELFCHECK


# CLI-only drift canary: ``marketplace-mcp doctor`` imports and calls
# vkusvill_selfcheck() directly. Deliberately NOT registered as an MCP tool.
async def vkusvill_selfcheck(ctx: Context | None = None) -> VkusvillSelfcheckResponse:
    """Probe VkusVill search and card HTML parsing without cache and return a tri-state verdict."""
    log_event("[M-VKUSVILL][SELFCHECK] start")
    checks: dict[str, VkusvillSelfcheckEntry] = {}
    probe_slug: str | None = None

    token = _BYPASS_CACHE.set(True)
    try:
        try:
            search = await vkusvill_search(query=_settings.selfcheck_query, page=1, limit=5, ctx=None)
            priced = [item for item in search.items if item.price_rub is not None]
            reason = R.price_gate(len(search.items), len(priced))
            if reason is None and not search.items:
                reason = "empty_search"
            elif reason is None and not search.meta.healthy:
                reason = "unhealthy"
            healthy = bool(search.items) and bool(priced) and search.meta.healthy
            notes = [] if healthy else (list(search.meta.warnings) or ["search parsed but produced no priced items"])
            checks["search"] = VkusvillSelfcheckEntry.model_validate(
                {
                    "state": "healthy" if healthy else "drift",
                    "detail": (f"returned={search.returned} total={search.total_available} priced={len(priced)}"),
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
            checks["search"] = VkusvillSelfcheckEntry.model_validate(err_entry)

        if probe_slug:
            try:
                card = await vkusvill_card(slug_or_url=probe_slug, ctx=None)
                healthy = bool(card.title) and card.price_rub is not None and card.meta.healthy
                notes = (
                    [] if healthy else (list(card.meta.warnings) or ["card parsed but lacked title or everyday price"])
                )
                checks["card"] = VkusvillSelfcheckEntry.model_validate(
                    {
                        "state": "healthy" if healthy else "drift",
                        "detail": (
                            f"title={card.title[:35]!r} price={card.price_rub} "
                            f"unit={card.price_unit!r} in_stock={card.in_stock}"
                        ),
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
                checks["card"] = VkusvillSelfcheckEntry.model_validate(err_entry)
        else:
            checks["card"] = VkusvillSelfcheckEntry.model_validate(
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

    log_event("[M-VKUSVILL][SELFCHECK] done", status=status, checks=len(checks))
    return VkusvillSelfcheckResponse(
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
