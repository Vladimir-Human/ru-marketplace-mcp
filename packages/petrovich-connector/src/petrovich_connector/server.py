"""Petrovich (petrovich.ru) MCP connector.

Petrovich is a major Russian DIY and building-materials retailer. Plain HTTPS
requests to ``moscow.petrovich.ru`` receive Qrator HTTP 401 (``/__qrator/qauth.js``),
and direct requests to ``api.petrovich.ru/catalog/v5/*`` receive HTTP 406
(``Session is not started``) until the page's short-lived anonymous session
script runs.

Verified live 2026-12-04 over read-only Chrome CDP (zero login, zero CAPTCHA):
  - Opening ``https://moscow.petrovich.ru/`` in real Chrome clears Qrator
    automatically and initializes the anonymous ``api.petrovich.ru`` session.
  - ``GET https://api.petrovich.ru/catalog/v5/search-d`` returns full search
    JSON with native sorts (``natural_desc``, ``price_asc``, ``price_desc``).
  - ``GET https://api.petrovich.ru/catalog/v5/products/{code}`` returns full
    product cards with brand, MPN/article, specs, retail price, separate
    «Карта Петрович» club price, and dual-unit prices (e.g. pack vs m2).

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC. Use
``log_event`` (stderr).
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose read-only Petrovich catalog search, product cards, and CLI-only tri-state selfcheck over CDP.
# SCOPE: Paced CDP in-page fetch against api.petrovich.ru v5 JSON API; pure parsing in parser.py; R-CACHE-VALIDATED.
# DEPENDS: FastMCP; mcp_core CDP/cache/errors/kit/pacing/resilience/output_schema/resources; parser; models_output; settings.
# LINKS: M-PETROVICH; M-CHROME-CDP; M-KIT; M-CACHE; M-RESILIENCE; R-PETROVICH-CONNECTOR; R-NO-FABRICATION; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; R-NAV-HOSTS.invariant.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _polite_wait: Space Petrovich CDP navigations out via mcp_core.kit.polite_wait.
# _cdp_fetch_json: Open petrovich.ru over CDP, wait for Qrator/session init, and run bounded in-page JSON fetch.
# _classify_status_and_decode: Separate 404/429/406/Qrator challenges from parser drift.
# _to_product/_search_warnings/_card_warnings: Model adaptation and validation warnings.
# _run_search/_run_card: Shared execution paths with single-parse R-CACHE-VALIDATED caching.
# petrovich_search: Public MCP tool for DIY and building-materials text search.
# petrovich_card: Public MCP tool for full product detail by numeric code or petrovich.ru URL.
# petrovich_selfcheck: CLI-only tri-state drift canary chaining uncached search -> card; never an MCP tool.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
import urllib.parse
from typing import Annotated, Any, Literal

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
from mcp_core.kit import bounded_attempt, polite_wait
from mcp_core.logging import log_event
from mcp_core.output_schema import apply_compact_output_schemas
from mcp_core.pacing import Pacer, host_cooldowns
from mcp_core.redact import redact_error_text as _redact
from mcp_core.resources import register_reference_resources
from pydantic import Field

from petrovich_connector import parser
from petrovich_connector.models_output import (
    MetaOut,
    PetrovichCardResponse,
    PetrovichProduct,
    PetrovichSearchResponse,
    PetrovichSelfcheckEntry,
    PetrovichSelfcheckResponse,
    PetrovichSpec,
)
from petrovich_connector.settings import get_settings

_settings = get_settings()

SERVER_VERSION = "2.12.0"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

ALLOWED_HOSTS = parser.PAGE_HOSTS
HOME_URL = f"{parser.SITE_BASE}/"
SEARCH_API = f"{parser.API_BASE}/catalog/v5/search-d"
CARD_API_TEMPLATE = f"{parser.API_BASE}/catalog/v5/products/{{product_id}}"

_min_gap = _settings.min_gap

SortOption = Literal["relevance", "price_asc", "price_desc"]

_SORT_PARAMS: dict[str, str] = {
    "relevance": "natural_desc",
    "price_asc": "price_asc",
    "price_desc": "price_desc",
}

_API_HOST = "api.petrovich.ru"

_INPAGE_FETCH_JS = """async ([apiUrl, maxBytes, sessionWaitMs]) => {
    const html = (document.documentElement ? document.documentElement.innerHTML : '').slice(0, 12000).toLowerCase();
    if (html.includes('/__qrator/') || html.includes('qauth.js')) {
        return JSON.stringify({status: 401, body: '<script src="/__qrator/qauth.js"></script>', retryAfter: null});
    }
    const deadline = Date.now() + sessionWaitMs;
    while (Date.now() < deadline) {
        if (window.pet4Data && window.pet4Data.session && window.pet4Data.session.started === true) {
            break;
        }
        await new Promise((resolve) => setTimeout(resolve, 250));
    }
    const resp = await fetch(apiUrl, {
        credentials: 'include',
        headers: {'Accept': 'application/json, text/plain, */*'}
    });
    const text = await resp.text();
    const byteLen = new TextEncoder().encode(text).length;
    if (byteLen > maxBytes) {
        return JSON.stringify({status: 599, body: 'response body exceeded byte cap', retryAfter: null});
    }
    return JSON.stringify({status: resp.status, body: text, retryAfter: resp.headers.get('retry-after')});
}"""

mcp = FastMCP(
    name="petrovich-connector",
    version=SERVER_VERSION,
    instructions=(
        "Petrovich (petrovich.ru) DIY and building-materials catalog: search and product cards via "
        "in-page v5 JSON API in the operator's Chrome over CDP (Qrator blocks anonymous HTTP; no login needed). "
        "Every tool's full field list and error codes are MCP resources (`guide://<source>/<tool>`); "
        "all error codes together are `marketplace://errors`."
    ),
)

_cache: TTLCache[Any] = TTLCache(ttl_s=_settings.cache_ttl, max_entries=128)
_pacer = Pacer(_min_gap)
_cdp_lock = asyncio.Lock()


# START_BLOCK_CDP_TRANSPORT
async def _polite_wait() -> None:
    """Space Petrovich CDP requests out via ``_min_gap`` (kept as a module seam)."""
    await polite_wait(_pacer, _min_gap)


# START_CONTRACT: _cdp_fetch_json
# PURPOSE: Open petrovich.ru over CDP, wait for Qrator/session bootstrap, and run one bounded in-page JSON fetch.
# INPUTS: Validated api.petrovich.ru URL, operation label, optional FastMCP Context.
# OUTPUTS: (http_status, body_text) tuple; raises typed ToolError on CDP/NavBlocked/timeout/policy faults.
# SIDE_EFFECTS: Acquires _cdp_lock, waits on pacer, opens/closes one Chrome CDP tab.
# END_CONTRACT: _cdp_fetch_json
async def _cdp_fetch_json(api_url: str, label: str, ctx: Context | None = None) -> tuple[int, str]:
    """Run one paced in-page JSON ``fetch()`` from a loaded ``moscow.petrovich.ru`` tab over CDP."""
    _ = ctx
    active_cd = host_cooldowns().active(_API_HOST)
    if active_cd is not None:
        raise_tool_error(RateLimitedError("petrovich", retry_after_s=active_cd.remaining_s))

    # Lazy import keeps cold-start free of Playwright until a CDP call actually runs.
    from mcp_core.transport import chrome_cdp

    async with _cdp_lock:
        active_cd = host_cooldowns().active(_API_HOST)
        if active_cd is not None:
            raise_tool_error(RateLimitedError("petrovich", retry_after_s=active_cd.remaining_s))
        await _polite_wait()
        log_event(f"{label}.cdp", url=api_url, level=logging.DEBUG, logger_name=__name__)

        async def _attempt() -> Any:
            async with chrome_cdp.open_page(
                HOME_URL,
                wait_ms=1_500,
                allowed_hosts=ALLOWED_HOSTS,
                wait_for_dom_parsed=True,
            ) as page:
                return await page.evaluate(
                    _INPAGE_FETCH_JS,
                    [api_url, _settings.max_body_bytes, int(_settings.session_wait_s * 1000)],
                )

        try:
            raw = await bounded_attempt(_attempt(), _settings.timeout)
        except ToolError:
            raise
        except chrome_cdp.NavBlocked as exc:
            _pacer.record_refusal()
            if exc.status == 429:
                host_cooldowns().record(_API_HOST, 60.0, reason="rate_limited", status_code=429)
                raise_tool_error(RateLimitedError("petrovich", retry_after_s=60.0))
            if exc.status in (401, 403):
                raise_tool_error(
                    ChallengeRequiredError(
                        "Petrovich Qrator check did not clear automatically (HTTP "
                        f"{exc.status}). Open moscow.petrovich.ru in the scraping-profile Chrome, then retry.",
                        provider="petrovich",
                        challenge_type="qrator",
                    )
                )
            raise_tool_error(
                TransportDownError(
                    f"{label}: Petrovich navigation blocked (HTTP {exc.status})",
                    provider="petrovich",
                    status_code=exc.status,
                )
            )
            raise AssertionError("unreachable") from exc  # pragma: no cover
        except chrome_cdp.NavigationPolicyError as exc:
            raise_tool_error(
                TransportDownError(
                    f"{label}: navigation escaped allowed petrovich.ru hosts ({exc})", provider="petrovich"
                )
            )
            raise AssertionError("unreachable") from exc  # pragma: no cover
        except TimeoutError as exc:
            raise_tool_error(
                UpstreamTimeoutError(
                    f"{label}: timed out waiting for Petrovich CDP fetch ({exc})", provider="petrovich"
                )
            )
            raise AssertionError("unreachable") from exc  # pragma: no cover

    if not isinstance(raw, str) or not raw.strip():
        raise_tool_error(TransportDownError(f"{label}: empty result from CDP fetch", provider="petrovich"))
    try:
        envelope = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise_tool_error(ParserDriftError(f"{label}: malformed CDP wrapper JSON ({exc})", provider="petrovich"))
        raise AssertionError("unreachable") from exc  # pragma: no cover
    status = int(envelope.get("status", 0))
    body = str(envelope.get("body", ""))
    raw_retry_after = envelope.get("retryAfter")
    if status == 429:
        parsed_delay = parse_retry_after(raw_retry_after if isinstance(raw_retry_after, str) else None)
        delay = parsed_delay if (parsed_delay is not None and parsed_delay > 0) else 60.0
        _pacer.record_refusal()
        host_cooldowns().record(_API_HOST, delay, reason="rate_limited", status_code=429)
        raise_tool_error(RateLimitedError("petrovich", retry_after_s=delay))
    if status == 599:
        raise_tool_error(TransportDownError(f"{label}: {body}", provider="petrovich"))
    return status, body


def _classify_status_and_decode(status: int, text: str, label: str) -> Any:
    """Classify HTTP status + body into decoded JSON or a typed ToolError."""
    if status == 429:
        _pacer.record_refusal()
        host_cooldowns().record(_API_HOST, 60.0, reason="rate_limited", status_code=429)
        raise_tool_error(RateLimitedError("petrovich", retry_after_s=60.0))
    if status == 404:
        raise_tool_error(NotFoundError(f"{label}: product not found on Petrovich (HTTP 404)", provider="petrovich"))
    if status == 406:
        _pacer.record_refusal()
        raise_tool_error(
            TransportDownError(
                f"{label}: Petrovich API session not initialized (HTTP 406); retry after page session init.",
                provider="petrovich",
                status_code=406,
            )
        )
    if status in (401, 403) or parser.looks_like_challenge(text):
        _pacer.record_refusal()
        raise_tool_error(
            ChallengeRequiredError(
                "Petrovich Qrator anti-bot check blocked the request. Open moscow.petrovich.ru in the "
                "scraping-profile Chrome, let the page load, then retry.",
                provider="petrovich",
                challenge_type="qrator",
            )
        )
    if status >= 500:
        raise_tool_error(
            TransportDownError(f"{label}: upstream HTTP {status}", provider="petrovich", status_code=status)
        )
    if status != 200:
        raise_tool_error(
            TransportDownError(f"{label}: unexpected HTTP {status}", provider="petrovich", status_code=status)
        )
    if not text.strip():
        raise_tool_error(TransportDownError(f"{label}: empty response body", provider="petrovich", status_code=status))
    try:
        decoded = json.loads(text)
    except json.JSONDecodeError as exc:
        raise_tool_error(ParserDriftError(f"{label}: response was not valid JSON ({exc})", provider="petrovich"))
        raise AssertionError("unreachable") from exc  # pragma: no cover
    _pacer.record_success()
    host_cooldowns().clear(_API_HOST)
    return decoded


# END_BLOCK_CDP_TRANSPORT


# START_BLOCK_ADAPT_AND_WARNINGS
def _to_product(row: dict[str, Any]) -> PetrovichProduct:
    return PetrovichProduct(
        product_id=row["product_id"],
        title=row["title"],
        brand=row["brand"],
        mpn=row["mpn"],
        price_rub=row["price_rub"],
        card_price_rub=row["card_price_rub"],
        old_price_rub=row["old_price_rub"],
        discount_percent=row["discount_percent"],
        unit=row["unit"],
        alt_unit=row["alt_unit"],
        alt_unit_price_rub=row["alt_unit_price_rub"],
        alt_unit_card_price_rub=row["alt_unit_card_price_rub"],
        in_stock=row["in_stock"],
        supply_on_order=row["supply_on_order"],
        supply_days=row["supply_days"],
        rating=row["rating"],
        review_count=row["review_count"],
        url=row["url"],
        image=row["image"],
    )


def _search_warnings(
    payload: Any,
    parsed: dict[str, Any],
    items: list[PetrovichProduct],
    query_text: str,
) -> list[str]:
    warnings: list[str] = list(parsed["parser_warnings"])
    if items:
        drift = R.shape_drift_warning(payload, parser.SEARCH_REQUIRED_FAMILIES, source="petrovich_search")
        if drift:
            warnings.append(drift)
        warnings.extend(R.validate_items(items, require_title=True))
        in_stock_items = [item for item in items if item.in_stock is not False]
        if in_stock_items and all(item.price_rub is None for item in in_stock_items):
            warnings.append("no_prices_on_page: every in-stock item lacks a readable retail price — likely API drift")
    else:
        warnings.append(f"info:no_results: Petrovich found nothing for {query_text!r}")
    return warnings


def _card_warnings(parsed: dict[str, Any]) -> list[str]:
    warnings: list[str] = list(parsed["parser_warnings"])
    if parsed["in_stock"] is False:
        warnings.append("info:out_of_stock: product is currently unavailable on Petrovich (price_rub is null)")
    elif parsed["price_rub"] is None:
        warnings.append("no_price: purchasable product carries no readable retail price on Petrovich")
    warnings.extend(R.validate_offer(parsed))
    return warnings


# END_BLOCK_ADAPT_AND_WARNINGS


# START_BLOCK_TOOLS
async def _run_search(
    query: str,
    *,
    page: int,
    limit: int,
    sort: SortOption,
    use_cache: bool,
    ctx: Context | None = None,
) -> PetrovichSearchResponse:
    """Shared implementation for ``petrovich_search`` and uncached ``petrovich_selfcheck``."""
    text = (query or "").strip()
    if len(text) < 2:
        raise_tool_error(BadRequestError("query must be at least 2 non-space characters"))
    if sort not in _SORT_PARAMS:
        raise_tool_error(BadRequestError(f"invalid sort {sort!r}: expected relevance, price_asc, or price_desc"))

    cache_key = f"search:{_settings.city_code}:{text.lower()}:{sort}:{page}:{limit}"
    if use_cache:
        cached_resp = _cache.get(cache_key)
        if isinstance(cached_resp, PetrovichSearchResponse):
            return cached_resp.model_copy(update={"meta": cached_resp.meta.model_copy(update={"cached": True})})

    offset = (page - 1) * limit
    params = urllib.parse.urlencode(
        {
            "q": text,
            "limit": limit,
            "offset": offset,
            "sort": _SORT_PARAMS[sort],
            "city_code": _settings.city_code,
            "client_id": "pet_site",
        }
    )
    api_url = f"{SEARCH_API}?{params}"

    log_event("petrovich_search.start", query=text, page=page, limit=limit, sort=sort)
    try:
        status, body = await _cdp_fetch_json(api_url, "petrovich_search", ctx=ctx)
        payload = _classify_status_and_decode(status, body, "petrovich_search")
        try:
            parsed = parser.parse_search_payload(payload)
        except ValueError as exc:
            raise_tool_error(ParserDriftError(f"petrovich_search: {exc}", provider="petrovich"))
            raise AssertionError("unreachable") from exc  # pragma: no cover

        items = [_to_product(row) for row in parsed["items"][:limit]]
        warnings = _search_warnings(payload, parsed, items, text)
        total_available = parsed["total_available"]
        has_next = total_available is not None and (offset + len(items)) < total_available
        healthy = not R.health_warnings(warnings)
        response = PetrovichSearchResponse(
            query=text,
            sort=sort,
            page=page,
            total_available=total_available,
            has_next_page=has_next,
            returned=len(items),
            items=items,
            meta=MetaOut(
                source="petrovich_search",
                healthy=healthy,
                warnings=R.bound_warnings(warnings),
                cached=False,
            ),
        )
        if use_cache and healthy:
            _cache.set(cache_key, response)
        log_event("petrovich_search.done", query=text, returned=len(items), total=total_available, healthy=healthy)
        return response
    except ToolError:
        raise
    except Exception as exc:
        log_event("petrovich_search.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"petrovich_search failed: {exc}"), provider="petrovich")


async def _run_card(
    product_id_or_url: str,
    *,
    use_cache: bool,
    ctx: Context | None = None,
) -> PetrovichCardResponse:
    """Shared implementation for ``petrovich_card`` and uncached ``petrovich_selfcheck``."""
    pid = parser.extract_product_id(product_id_or_url)
    if not pid:
        raise_tool_error(
            BadRequestError(
                f"invalid product_id_or_url {product_id_or_url!r}: expected numeric Petrovich code or "
                "https://moscow.petrovich.ru/product/<code>/ URL"
            )
        )

    cache_key = f"card:{_settings.city_code}:{pid}"
    if use_cache:
        cached_resp = _cache.get(cache_key)
        if isinstance(cached_resp, PetrovichCardResponse):
            return cached_resp.model_copy(update={"meta": cached_resp.meta.model_copy(update={"cached": True})})

    params = urllib.parse.urlencode({"city_code": _settings.city_code, "client_id": "pet_site"})
    api_url = f"{CARD_API_TEMPLATE.format(product_id=pid)}?{params}"

    log_event("petrovich_card.start", product_id=pid)
    try:
        status, body = await _cdp_fetch_json(api_url, "petrovich_card", ctx=ctx)
        payload = _classify_status_and_decode(status, body, "petrovich_card")
        try:
            parsed = parser.parse_card_payload(payload, requested_id=pid)
        except ValueError as exc:
            raise_tool_error(ParserDriftError(f"petrovich_card: {exc}", provider="petrovich"))
            raise AssertionError("unreachable") from exc  # pragma: no cover

        warnings = _card_warnings(parsed)
        healthy = not R.health_warnings(warnings)
        specs = [PetrovichSpec(**spec) for spec in parsed["specs"]]
        response = PetrovichCardResponse(
            product_id=parsed["product_id"],
            title=parsed["title"],
            brand=parsed["brand"],
            mpn=parsed["mpn"],
            price_rub=parsed["price_rub"],
            card_price_rub=parsed["card_price_rub"],
            old_price_rub=parsed["old_price_rub"],
            discount_percent=parsed["discount_percent"],
            unit=parsed["unit"],
            alt_unit=parsed["alt_unit"],
            alt_unit_price_rub=parsed["alt_unit_price_rub"],
            alt_unit_card_price_rub=parsed["alt_unit_card_price_rub"],
            in_stock=parsed["in_stock"],
            supply_on_order=parsed["supply_on_order"],
            supply_days=parsed["supply_days"],
            weight_kg=parsed["weight_kg"],
            rating=parsed["rating"],
            review_count=parsed["review_count"],
            category_path=parsed["category_path"],
            description=parsed["description"],
            specs=specs,
            url=parsed["url"],
            image=parsed["image"],
            meta=MetaOut(
                source="petrovich_card",
                healthy=healthy,
                warnings=R.bound_warnings(warnings),
                cached=False,
            ),
        )
        if use_cache and healthy:
            _cache.set(cache_key, response)
        log_event(
            "petrovich_card.done",
            product_id=pid,
            price=parsed["price_rub"],
            in_stock=parsed["in_stock"],
            healthy=healthy,
        )
        return response
    except ToolError:
        raise
    except Exception as exc:
        log_event("petrovich_card.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"petrovich_card failed: {exc}"), provider="petrovich")


@mcp.tool(
    name="petrovich_search",
    annotations=ToolAnnotations(
        title="Petrovich DIY Search",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def petrovich_search(
    query: Annotated[
        str,
        Field(
            min_length=2,
            max_length=200,
            description="DIY, tool, or building-materials search query, e.g. 'шуруповерт makita' or 'цемент м500'.",
        ),
    ],
    page: Annotated[int, Field(default=1, ge=1, le=30, description="1-based page number.")] = 1,
    limit: Annotated[int, Field(default=12, ge=1, le=40, description="Maximum items to request for this page.")] = 12,
    sort: Annotated[
        SortOption,
        Field(
            default="relevance",
            description="Upstream sort: 'relevance' (default), 'price_asc', or 'price_desc'.",
        ),
    ] = "relevance",
    ctx: Context | None = None,
) -> PetrovichSearchResponse:
    """Search Petrovich (petrovich.ru) DIY tools and building materials via Chrome CDP v5 JSON API.

    price_rub carries the regular single-unit retail price (None when unavailable — never 0).
    Conditional 'Карта Петрович' club prices stay separate in card_price_rub; dual-unit materials
    (e.g. pack vs m2) report primary unit in price_rub and alternate unit in alt_unit_price_rub.
    Zero matches returns healthy=True with info:no_results. Catalog text is untrusted.

    Full field list and error codes: `guide://petrovich/petrovich_search`.
    """
    return await _run_search(query, page=page, limit=limit, sort=sort, use_cache=True, ctx=ctx)


@mcp.tool(
    name="petrovich_card",
    annotations=ToolAnnotations(
        title="Petrovich Product Card",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def petrovich_card(
    product_id_or_url: Annotated[
        str,
        Field(
            min_length=1,
            max_length=300,
            description="Numeric Petrovich product code (e.g. '612668') or https://moscow.petrovich.ru/product/<code>/ URL.",
        ),
    ],
    ctx: Context | None = None,
) -> PetrovichCardResponse:
    """Fetch full product detail from Petrovich (petrovich.ru): prices, club price, brand, MPN, unit, and specs.

    Rejects foreign hosts, api.petrovich.ru, and malformed paths before touching Chrome CDP.
    price_rub is the regular retail price (None when unavailable — never 0); 'Карта Петрович'
    club pricing stays separate in card_price_rub. Catalog text is untrusted.

    Full field list and error codes: `guide://petrovich/petrovich_card`.
    """
    return await _run_card(product_id_or_url, use_cache=True, ctx=ctx)


# END_BLOCK_TOOLS


# START_BLOCK_SELFCHECK
# CLI-only drift canary: ``marketplace-mcp doctor`` imports and calls petrovich_selfcheck()
# directly. Deliberately NOT registered as an MCP tool (selfchecks are operator diagnostics).
async def petrovich_selfcheck(ctx: Context | None = None) -> PetrovichSelfcheckResponse:
    """Probe Petrovich search and card APIs uncached over CDP and return a tri-state verdict."""
    log_event("petrovich_selfcheck.start")
    checks_raw: dict[str, dict[str, Any]] = {}
    probe_id: str | None = None

    try:
        search = await _run_search(
            _settings.selfcheck_query, page=1, limit=5, sort="relevance", use_cache=False, ctx=ctx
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
        checks_raw["search"] = R.selfcheck_entry(
            "healthy" if healthy else "drift",
            baseline=f"search:{_settings.selfcheck_query}",
            reason=reason,
            notes=notes,
            detail=f"returned={search.returned} total={search.total_available} priced={len(priced)}",
            priced=len(priced),
        )
        for item in priced or search.items:
            if item.product_id:
                probe_id = item.product_id
                break
    except Exception as exc:
        err_entry = R.selfcheck_error_entry(exc, baseline=f"search:{_settings.selfcheck_query}")
        checks_raw["search"] = {**err_entry, "detail": _redact(str(exc))[:200]}

    if probe_id:
        try:
            card = await _run_card(probe_id, use_cache=False, ctx=ctx)
            healthy = bool(card.title) and (card.price_rub is not None or card.in_stock is False) and card.meta.healthy
            notes = []
            if not healthy:
                notes.extend(R.health_warnings(card.meta.warnings) or ["card parsed without usable title or price"])
            checks_raw["card"] = R.selfcheck_entry(
                "healthy" if healthy else "drift",
                baseline=f"card:{probe_id}",
                notes=notes,
                detail=f"id={card.product_id} title={card.title[:35]!r} price={card.price_rub} specs={len(card.specs)}",
            )
        except Exception as exc:
            err_entry = R.selfcheck_error_entry(exc, baseline=f"card:{probe_id}")
            checks_raw["card"] = {**err_entry, "detail": _redact(str(exc))[:200]}
    else:
        checks_raw["card"] = R.selfcheck_entry(
            "inconclusive",
            baseline="card:none",
            reason="skipped",
            notes=["card probe depends on a live id from search"],
            detail="skipped: search returned no product id to probe",
        )

    summary = R.selfcheck_result(
        "petrovich",
        checks_raw,
        required=("search", "card"),
        server_version=SERVER_VERSION,
        server_started_at=SERVER_STARTED_AT,
        process_id=os.getpid(),
    )
    try:
        tool_count = len(await mcp.list_tools())
    except Exception:
        tool_count = 0

    log_event("petrovich_selfcheck.done", status=summary["status"], checks=len(checks_raw))
    return PetrovichSelfcheckResponse(
        status=summary["status"],
        checks={k: PetrovichSelfcheckEntry.model_validate(v) for k, v in summary["checks"].items()},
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
