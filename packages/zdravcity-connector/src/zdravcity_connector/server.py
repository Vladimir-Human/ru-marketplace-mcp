"""Zdravcity (zdravcity.ru) Russian online pharmacy MCP connector.

Reads Zdravcity's public Next.js SSR pages anonymously over paced HTTPS:
  - ``GET https://zdravcity.ru/search/?what=<q>(&PAGEN_1=<page>)``
  - ``GET https://zdravcity.ru/p_<alias>.html``

Data-truth invariants:
  - Read-only pharmacy catalog & price facts ONLY — zero medical advice or
    dosing guidance.
  - Direct warehouse order prices (``price_rub``) stay strictly separate from
    in-pharmacy reservation prices (``booking_price_rub`` / ``booking_only``).
  - Missing, zero or out-of-stock prices are ``None``, never ``0``.
  - Reviewer personal usernames are omitted (R-NO-PERSONAL-DATA).
  - Only validated healthy responses enter ``_cache`` (R-CACHE-VALIDATED);
    ``zdravcity_selfcheck`` bypasses ``_cache``.

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC.
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose read-only Zdravcity pharmacy search, product cards and CLI-only tri-state selfcheck.
# SCOPE: Anonymous paced HTTPS reads against zdravcity.ru; strict host validation; validated TTL caching.
# DEPENDS: FastMCP; httpx; mcp_core transport/cache/errors/logging/output_schema/redact/resilience/resources/sources; parser; models_output; settings.
# LINKS: M-ZDRAVCITY; M-ZDRAVCITY-PARSER; M-ZDRAVCITY-MODELS; M-ZDRAVCITY-SETTINGS; M-HTTP-TIER; M-CACHE; R-NO-FABRICATION; R-NO-PERSONAL-DATA; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; R-NAV-HOSTS.invariant.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _proxy: Resolve ZDRAVCITY_PROXY or standard HTTPS/ALL proxy env vars.
# _request_raw: Paced, byte-capped HTTP GET with follow_redirects=False and TimeoutException caught before TransportError.
# _fetch_html: Classify HTTP 404/429/3xx/5xx and DDoS-Guard refusal walls.
# zdravcity_search: Search Zdravcity catalog with PAGEN_1 pagination and order-vs-booking price separation.
# zdravcity_card: Fetch product card facts and anonymized reviews by validated alias or zdravcity.ru URL.
# zdravcity_selfcheck: CLI-only uncached tri-state drift canary gated on R.price_gate; not an MCP tool.
# END_MODULE_MAP

from __future__ import annotations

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
    TransportDownError,
    UpstreamTimeoutError,
    raise_tool_error,
)
from mcp_core.logging import log_event
from mcp_core.output_schema import apply_compact_output_schemas
from mcp_core.pacing import host_cooldowns, normalize_host
from mcp_core.redact import redact_error_text as _redact
from mcp_core.resources import register_reference_resources
from mcp_core.sources import BY_NAME
from mcp_core.transport.http_tier import (
    DEFAULT_USER_AGENT,
    BodyTooLargeError,
    RateLimiter,
    build_client,
    get_text_with_retries,
    proxy_from_env,
)
from pydantic import Field

from zdravcity_connector import parser
from zdravcity_connector.models_output import (
    MetaOut,
    ZdravcityCardResponse,
    ZdravcitySearchResponse,
    ZdravcitySelfcheckEntry,
    ZdravcitySelfcheckResponse,
)
from zdravcity_connector.settings import get_settings

_settings = get_settings()

SERVER_VERSION = "3.1.2"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

SITE_BASE = parser.SITE_BASE
ALLOWED_HOSTS: tuple[str, ...] = (
    BY_NAME["zdravcity"].page_hosts if "zdravcity" in BY_NAME else parser.DEFAULT_ALLOWED_HOSTS
)

HEADERS: dict[str, str] = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8",
    "Referer": f"{SITE_BASE}/",
}

mcp = FastMCP(
    name="zdravcity-connector",
    version=SERVER_VERSION,
    instructions=(
        "Zdravcity (zdravcity.ru) Russian online pharmacy: read-only catalog search and product "
        "cards (warehouse order vs in-pharmacy booking prices, dosage, pack count, active "
        "substances and manufacturer; never medical advice). "
        "Every tool's full field list and error codes are MCP resources (`guide://<source>/<tool>`); "
        "all error codes together are `marketplace://errors`."
    ),
)

_limiter = RateLimiter(min_gap_s=_settings.min_gap)
_cache: TTLCache[Any] = TTLCache(ttl_s=_settings.cache_ttl, max_entries=128)


# START_BLOCK_HTTP_TRANSPORT
def _proxy() -> str | None:
    return (_settings.proxy.get_secret_value() or "").strip() or proxy_from_env("ZDRAVCITY_PROXY")


async def _request_raw(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    label: str = "zdravcity",
) -> tuple[int, str]:
    target = f"{url}?{urllib.parse.urlencode(params)}" if params else url
    log_event(f"[M-ZDRAVCITY][HTTP] {label} GET {url}", level=logging.DEBUG, logger_name=__name__)
    client = build_client(timeout_s=_settings.timeout, headers=HEADERS, proxy=_proxy())
    async with client:
        try:
            return await get_text_with_retries(
                client,
                target,
                max_bytes=_settings.max_body_bytes,
                retries=_settings.net_retries,
                backoff_s=_settings.net_backoff_s,
                limiter=_limiter,
                default_429_cooldown_s=30.0,
            )
        except RateLimitedError as exc:
            raise_tool_error(RateLimitedError("zdravcity", retry_after_s=exc.retry_after_s))
            raise AssertionError("unreachable") from exc  # pragma: no cover
        except BodyTooLargeError as exc:
            raise_tool_error(TransportDownError(f"{label}: {_redact(str(exc))}", provider="zdravcity"))
            raise AssertionError("unreachable") from exc  # pragma: no cover
        except httpx.TimeoutException as exc:
            detail = _redact(str(exc)).strip() or "(timeout)"
            raise_tool_error(UpstreamTimeoutError(f"{label}: {type(exc).__name__}: {detail}", provider="zdravcity"))
            raise AssertionError("unreachable") from exc  # pragma: no cover
        except httpx.TransportError as exc:
            detail = _redact(str(exc)).strip() or "(no message)"
            raise_tool_error(TransportDownError(f"{label}: {type(exc).__name__}: {detail}", provider="zdravcity"))
            raise AssertionError("unreachable") from exc  # pragma: no cover


async def _fetch_html(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    label: str = "zdravcity",
) -> str:
    status, body = await _request_raw(url, params=params, label=label)
    if status == 429:
        host = normalize_host(urllib.parse.urlsplit(url).hostname or "")
        active = host_cooldowns().active(host) if host else None
        raise_tool_error(RateLimitedError("zdravcity", retry_after_s=active.remaining_s if active else None))
    if status == 404:
        raise_tool_error(NotFoundError(f"{label}: product not found on Zdravcity", provider="zdravcity"))
    if status != 200:
        raise_tool_error(
            TransportDownError(f"{label}: upstream HTTP {status}", provider="zdravcity", status_code=status)
        )
    if not body.strip():
        raise_tool_error(TransportDownError(f"{label}: empty response body", provider="zdravcity"))
    if parser.looks_like_wall_html(body):
        raise_tool_error(
            TransportDownError(
                f"{label}: Zdravcity returned a DDoS-Guard or captcha refusal page", provider="zdravcity"
            )
        )
    return body


# END_BLOCK_HTTP_TRANSPORT


# START_BLOCK_MCP_TOOLS
@mcp.tool(
    name="zdravcity_search",
    title="Zdravcity Pharmacy Search",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def zdravcity_search(
    query: Annotated[
        str,
        Field(
            description="Product name, active substance (МНН), dosage or pack query (e.g. 'ибупрофен 400').",
            min_length=1,
            max_length=200,
        ),
    ],
    page: Annotated[int, Field(description="1-based result page number.", ge=1, le=50)] = 1,
    limit: Annotated[int, Field(description="Maximum items to return (1..24).", ge=1, le=24)] = 20,
    ctx: Context | None = None,
) -> ZdravcitySearchResponse:
    """Search Zdravcity (zdravcity.ru) for Russian online pharmacy catalog prices.

    Returns read-only catalog facts (dosage, pack count, active substances,
    brand, stock and prices) — never medical advice or dosing guidance.
    Direct warehouse order prices populate ``price_rub``; in-pharmacy
    reservation prices stay separate in ``booking_price_rub`` (booking-only
    items leave ``price_rub=None`` with ``booking_only=True``). Missing prices
    are ``None``, never ``0``. Zero matches is an honest empty result.

    Full field list and error codes: `guide://zdravcity/zdravcity_search`.
    """
    _ = ctx
    clean_query = query.strip()
    if not clean_query:
        raise_tool_error(BadRequestError("query must not be empty"))
    cache_key = ("search", clean_query.lower(), page, limit)

    async def _fetch_and_parse() -> ZdravcitySearchResponse:
        params: dict[str, Any] = {"what": clean_query}
        if page > 1:
            params["PAGEN_1"] = page
        html = await _fetch_html(f"{SITE_BASE}/search/", params=params, label="zdravcity_search")
        try:
            items, total, pages_count, region_label, warnings = parser.parse_search_html(html)
        except ValueError as exc:
            raise_tool_error(ParserDriftError(f"zdravcity_search: {exc}", provider="zdravcity"))
            raise AssertionError("unreachable") from exc  # pragma: no cover

        trimmed = items[:limit]
        if not trimmed:
            if total == 0 or total is None:
                warnings.append("info: Zdravcity reported 0 matches for this query")
            elif page > 1:
                warnings.append(f"info: page {page} is past the end of results (total={total})")
            else:
                raise_tool_error(
                    ParserDriftError(
                        f"zdravcity_search: page 1 returned 0 items despite total={total}", provider="zdravcity"
                    )
                )
        else:
            in_stock_rows = [item for item in trimmed if item.in_stock is not False]
            if not in_stock_rows:
                warnings.append("info:all_out_of_stock: Zdravcity reported all returned items out of stock")
            elif all(item.price_rub is None and item.booking_price_rub is None for item in in_stock_rows):
                warnings.append("no_prices: Zdravcity returned in-stock items with zero readable prices")

        meta = MetaOut(
            source="zdravcity_search", healthy=not R.health_warnings(warnings), warnings=R.bound_warnings(warnings)
        )
        response = ZdravcitySearchResponse(
            status="success",
            query=clean_query,
            page=page,
            pages_count=pages_count,
            total=total,
            region_label=region_label,
            count=len(trimmed),
            items=trimmed,
        )
        response.meta = meta
        return response

    return await _cache.get_or_fetch(cache_key, _fetch_and_parse, cache_if=lambda resp: resp.meta.healthy)


@mcp.tool(
    name="zdravcity_card",
    title="Zdravcity Product Card",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def zdravcity_card(
    alias_or_url: Annotated[
        str,
        Field(
            description=(
                "Zdravcity product alias from zdravcity_search or full https://zdravcity.ru/p_<alias>.html URL."
            ),
            min_length=1,
            max_length=400,
        ),
    ],
    ctx: Context | None = None,
) -> ZdravcityCardResponse:
    """Read a Zdravcity product card with order/booking prices and catalog facts.

    Returns read-only catalog facts (dosage, pack count, active substances,
    manufacturer, country, dispensing status, stock and anonymized reviews) —
    never medical advice. ``price_rub`` holds the warehouse order price and
    stays ``None`` for booking-only items (``booking_price_rub``). Reviewer
    personal usernames are omitted.

    Full field list and error codes: `guide://zdravcity/zdravcity_card`.
    """
    _ = ctx
    alias = parser.parse_product_input(alias_or_url, allowed_hosts=ALLOWED_HOSTS)
    if alias is None:
        raise_tool_error(
            BadRequestError("alias_or_url must be a valid Zdravcity alias or https://zdravcity.ru/p_<alias>.html URL")
        )
        raise AssertionError("unreachable")  # pragma: no cover

    cache_key = ("card", alias)

    async def _fetch_and_parse() -> ZdravcityCardResponse:
        html = await _fetch_html(f"{SITE_BASE}/p_{alias}.html", label="zdravcity_card")
        try:
            card, warnings = parser.parse_card_html(html, expected_alias=alias)
        except ValueError as exc:
            raise_tool_error(ParserDriftError(f"zdravcity_card: {exc}", provider="zdravcity"))
            raise AssertionError("unreachable") from exc  # pragma: no cover
        card.meta = MetaOut(
            source="zdravcity_card", healthy=not R.health_warnings(warnings), warnings=R.bound_warnings(warnings)
        )
        return card

    return await _cache.get_or_fetch(cache_key, _fetch_and_parse, cache_if=lambda resp: resp.meta.healthy)


# END_BLOCK_MCP_TOOLS


# START_BLOCK_SELFCHECK
async def zdravcity_selfcheck(ctx: Context | None = None) -> ZdravcitySelfcheckResponse:
    """Uncached tri-state drift canary for Zdravcity (CLI-only — NOT registered as an MCP tool)."""
    _ = ctx
    checks: dict[str, dict[str, Any]] = {}
    query = _settings.selfcheck_query
    first_alias: str | None = None

    try:
        search_html = await _fetch_html(
            f"{SITE_BASE}/search/", params={"what": query}, label="zdravcity_selfcheck.search"
        )
        items, total, _pages, _region, _warnings = parser.parse_search_html(search_html)
        R.observe("search", {"items": items})
        identified = len(items)
        priced = sum(1 for item in items if item.price_rub is not None or item.booking_price_rub is not None)
        gate = R.price_gate(identified, priced)
        if identified == 0:
            checks["search"] = R.selfcheck_entry(
                "drift", baseline=f"query={query!r}", reason="empty_search", notes=[f"0 items parsed (total={total})"]
            )
        elif gate is not None:
            checks["search"] = R.selfcheck_entry(
                "drift",
                baseline=f"query={query!r}",
                reason=gate,
                notes=[f"{identified} items parsed, 0 with readable prices"],
                identified=identified,
                priced=priced,
            )
        else:
            checks["search"] = R.selfcheck_entry(
                "healthy",
                baseline=f"query={query!r}",
                notes=[f"{identified} items ({priced} priced, total={total})"],
                identified=identified,
                priced=priced,
            )
            first_alias = items[0].alias
    except Exception as exc:
        checks["search"] = R.selfcheck_error_entry(exc, baseline=f"query={query!r}")

    if not first_alias:
        checks["card"] = R.selfcheck_entry(
            "inconclusive",
            baseline="chained_from_search",
            reason="skipped",
            notes=["no alias discovered by search probe"],
        )
    else:
        try:
            card_html = await _fetch_html(f"{SITE_BASE}/p_{first_alias}.html", label="zdravcity_selfcheck.card")
            card, card_warnings = parser.parse_card_html(card_html)
            R.observe("card", card)
            if not card.title:
                checks["card"] = R.selfcheck_entry(
                    "drift", baseline=first_alias, reason="missing_title", notes=["card has no title"]
                )
            elif card.price_rub is None and card.booking_price_rub is None:
                checks["card"] = R.selfcheck_entry(
                    "drift", baseline=first_alias, reason="no_prices", notes=["card has no readable price"]
                )
            elif R.health_warnings(card_warnings):
                checks["card"] = R.selfcheck_entry(
                    "drift", baseline=first_alias, reason="unhealthy_card", notes=card_warnings[:3]
                )
            else:
                checks["card"] = R.selfcheck_entry(
                    "healthy",
                    baseline=first_alias,
                    notes=[f"price={card.price_rub}, booking={card.booking_price_rub}"],
                )
        except Exception as exc:
            checks["card"] = R.selfcheck_error_entry(exc, baseline=first_alias)

    summary = R.selfcheck_result("zdravcity", checks, required=("search", "card"))
    return ZdravcitySelfcheckResponse(
        status=summary["status"],
        connector="zdravcity",
        checks={name: ZdravcitySelfcheckEntry.model_validate(entry) for name, entry in summary["checks"].items()},
        server_version=SERVER_VERSION,
        server_started_at=SERVER_STARTED_AT,
        process_id=os.getpid(),
        config_loaded=True,
        tool_count=2,
    )


# END_BLOCK_SELFCHECK

apply_compact_output_schemas(mcp)
register_reference_resources(mcp)
