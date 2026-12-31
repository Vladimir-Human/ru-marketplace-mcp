"""Uteka (uteka.ru) Russian pharmacy price aggregator MCP connector.

Reads Uteka's public Nuxt 3 SSR pages over anonymous paced HTTPS:
  - ``GET https://uteka.ru/search/?query=<q>(&page=<p-1>)`` — search (0-based page)
  - ``GET https://uteka.ru/product/<slug>-<id>/`` — product card + partner pharmacy chain offers

Data-truth invariants:
  - Read-only pharmacy catalog & price facts ONLY — zero medical advice, dosing
    recommendations or clinical guidance.
  - Multi-pharmacy search hits keep ``price_rub=None`` and expose ``min_price_rub``..
    ``max_price_rub`` + ``pharmacy_count``.
  - Product cards preserve per-chain ``min_price_rub`` ("от X ₽") separately from
    verified fixed single-pharmacy offers (``has_other_prices=False`` and
    ``pharmacy_count == 1``).
  - Missing, zero or out-of-stock prices are ``None``, never ``0``.
  - Only validated healthy responses enter ``_cache`` (R-CACHE-VALIDATED);
    ``uteka_selfcheck`` bypasses ``_cache`` completely.

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC.
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose read-only Uteka pharmacy aggregator search, product cards and CLI-only tri-state selfcheck.
# SCOPE: Anonymous paced HTTPS reads against uteka.ru; strict host/redirect checks; validated TTL caching.
# DEPENDS: FastMCP; httpx; mcp_core transport/cache/errors/kit/logging/output_schema/redact/resilience/resources/sources; parser; models_output; settings.
# LINKS: M-UTEKA; M-UTEKA-PARSER; M-UTEKA-MODELS; M-UTEKA-SETTINGS; M-HTTP-TIER; M-CACHE; R-NO-FABRICATION; R-NO-PERSONAL-DATA; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; R-NAV-HOSTS.invariant.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _proxy: Resolve UTEKA_PROXY or standard HTTPS/ALL proxy env vars.
# _request_raw: Paced, byte-capped HTTP GET with follow_redirects=False and TimeoutException caught before TransportError.
# _fetch_html: Classify HTTP 404/429/3xx/5xx and DDoS-Guard walls, allowing at most 1 validated same-host product redirect.
# uteka_search: Search Uteka catalog with 0-based page mapping and honest aggregator range semantics.
# uteka_card: Fetch product catalog facts and partner pharmacy chain quotes by id or uteka.ru URL.
# uteka_selfcheck: CLI-only uncached tri-state drift canary gated on R.price_gate; not an MCP tool.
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
    TransportDownError,
    UpstreamTimeoutError,
    raise_tool_error,
)
from mcp_core.http import parse_retry_after
from mcp_core.kit import url_on_hosts
from mcp_core.logging import log_event
from mcp_core.output_schema import apply_compact_output_schemas
from mcp_core.pacing import host_cooldowns, normalize_host
from mcp_core.redact import redact_error_text as _redact
from mcp_core.resources import register_reference_resources
from mcp_core.sources import BY_NAME
from mcp_core.transport.http_tier import (
    DEFAULT_USER_AGENT,
    RETRYABLE_STATUSES,
    BodyTooLargeError,
    RateLimiter,
    build_client,
    proxy_from_env,
    read_capped_text,
)
from pydantic import Field

from uteka_connector import parser
from uteka_connector.models_output import (
    MetaOut,
    UtekaCardResponse,
    UtekaSearchResponse,
    UtekaSelfcheckEntry,
    UtekaSelfcheckResponse,
)
from uteka_connector.settings import get_settings

_settings = get_settings()

SERVER_VERSION = "3.1.2"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

SITE_BASE = parser.SITE_BASE
ALLOWED_HOSTS: tuple[str, ...] = BY_NAME["uteka"].page_hosts if "uteka" in BY_NAME else parser.DEFAULT_ALLOWED_HOSTS

HEADERS: dict[str, str] = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8",
    "Referer": f"{SITE_BASE}/",
}

mcp = FastMCP(
    name="uteka-connector",
    version=SERVER_VERSION,
    instructions=(
        "Uteka (uteka.ru) Russian pharmacy price aggregator: read-only catalog search and "
        "pharmacy-chain price comparison (dosage, pack count, active substance, manufacturer, "
        "and cross-pharmacy price spread; never medical advice). "
        "Every tool's full field list and error codes are MCP resources (`guide://<source>/<tool>`); "
        "all error codes together are `marketplace://errors`."
    ),
)

_limiter = RateLimiter(min_gap_s=_settings.min_gap)
_cache: TTLCache[Any] = TTLCache(ttl_s=_settings.cache_ttl, max_entries=128)


# START_BLOCK_HTTP_TRANSPORT
_DEFAULT_429_COOLDOWN_S = 30.0


def _proxy() -> str | None:
    return (_settings.proxy.get_secret_value() or "").strip() or proxy_from_env("UTEKA_PROXY")


# START_CONTRACT: _request_raw
# PURPOSE: Send one paced, byte-capped HTTP GET with follow_redirects=False and bounded retries.
# INPUTS: Target URL, optional query params, diagnostic label.
# OUTPUTS: Tuple of (status_code, body_text, location_header).
# SIDE_EFFECTS: Network I/O via httpx AsyncClient; never retries 429/4xx; catches TimeoutException before TransportError.
# END_CONTRACT: _request_raw
async def _request_raw(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    label: str = "uteka",
) -> tuple[int, str, str]:
    cooldowns = host_cooldowns()
    host = normalize_host(urllib.parse.urlsplit(url).hostname or "")
    if host:
        active = cooldowns.active(host)
        if active is not None:
            raise_tool_error(RateLimitedError("uteka", retry_after_s=active.remaining_s))

    client = build_client(timeout_s=_settings.timeout, headers=HEADERS, proxy=_proxy())
    retries = _settings.net_retries
    backoff_s = _settings.net_backoff_s
    last_exc: Exception | None = None
    last_result: tuple[int, str, str] | None = None

    async with client:
        for attempt in range(retries + 1):
            await _limiter.wait()
            log_event(f"[M-UTEKA][HTTP] {label} GET {url}", level=logging.DEBUG, logger_name=__name__)
            try:
                request = client.build_request("GET", url, params=params)
                response = await client.send(request, stream=True)
                try:
                    status_code = response.status_code
                    retry_after_s: float | None = None
                    if status_code == 429:
                        delay = parse_retry_after(response.headers.get("retry-after"))
                        retry_after_s = delay if (delay is not None and delay > 0) else _DEFAULT_429_COOLDOWN_S
                        if host:
                            cooldowns.record(host, retry_after_s, reason="rate_limited", status_code=429)
                    elif host and 200 <= status_code < 300:
                        cooldowns.clear(host)
                    limit = min(_settings.max_body_bytes, 64_000) if status_code >= 400 else _settings.max_body_bytes
                    text = await read_capped_text(response, limit)
                    location = response.headers.get("location") or ""
                    result = (status_code, text, location)
                finally:
                    await response.aclose()
                if status_code == 429:
                    raise_tool_error(RateLimitedError("uteka", retry_after_s=retry_after_s))
                if status_code in RETRYABLE_STATUSES and attempt < retries:
                    last_result = result
                    await asyncio.sleep(backoff_s * (2**attempt))
                    continue
                return result
            except BodyTooLargeError as exc:
                raise_tool_error(TransportDownError(f"{label}: {_redact(str(exc))}", provider="uteka"))
                raise AssertionError("unreachable") from exc  # pragma: no cover
            except httpx.TimeoutException as exc:
                last_exc = exc
                if attempt == retries:
                    detail = _redact(str(exc)).strip() or "(timeout)"
                    raise_tool_error(UpstreamTimeoutError(f"{label}: {type(exc).__name__}: {detail}", provider="uteka"))
                    raise AssertionError("unreachable") from exc  # pragma: no cover
                await asyncio.sleep(backoff_s * (2**attempt))
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt == retries:
                    detail = _redact(str(exc)).strip() or "(no message)"
                    raise_tool_error(TransportDownError(f"{label}: {type(exc).__name__}: {detail}", provider="uteka"))
                    raise AssertionError("unreachable") from exc  # pragma: no cover
                await asyncio.sleep(backoff_s * (2**attempt))

    if last_result is not None:
        return last_result
    detail = _redact(str(last_exc)).strip() if last_exc else "(unknown error)"
    raise_tool_error(TransportDownError(f"{label}: {detail}", provider="uteka"))
    raise AssertionError("unreachable")  # pragma: no cover


def _validate_product_redirect(base_url: str, location: str) -> str | None:
    if not location:
        return None
    resolved = urllib.parse.urljoin(base_url, location.strip())
    if not url_on_hosts(resolved, ALLOWED_HOSTS):
        return None
    parsed = parser.parse_product_input(resolved, allowed_hosts=ALLOWED_HOSTS)
    if parsed is None or parsed[0] != "slug":
        return None
    return f"{SITE_BASE}/product/{parsed[1]}/"


async def _fetch_html(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    label: str = "uteka",
    allow_single_product_redirect: bool = False,
) -> str:
    status, body, location = await _request_raw(url, params=params, label=label)
    if allow_single_product_redirect and status in (301, 302, 307, 308):
        target = _validate_product_redirect(url, location)
        if target is None:
            raise_tool_error(
                TransportDownError(f"{label}: refused unvalidated redirect (HTTP {status})", provider="uteka")
            )
            raise AssertionError("unreachable")  # pragma: no cover
        status, body, _loc2 = await _request_raw(target, label=f"{label}.redirect")

    if status == 429:
        raise_tool_error(RateLimitedError("uteka"))
    if status == 404:
        raise_tool_error(NotFoundError(f"{label}: product not found on Uteka", provider="uteka"))
    if status != 200:
        raise_tool_error(TransportDownError(f"{label}: upstream HTTP {status}", provider="uteka", status_code=status))
    if not body.strip():
        raise_tool_error(TransportDownError(f"{label}: empty response body", provider="uteka"))
    if parser.looks_like_wall_html(body):
        raise_tool_error(
            TransportDownError(f"{label}: Uteka returned a DDoS-Guard or captcha refusal page", provider="uteka")
        )
    return body


# END_BLOCK_HTTP_TRANSPORT


# START_BLOCK_MCP_TOOLS
@mcp.tool(
    name="uteka_search",
    title="Uteka Pharmacy Search",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def uteka_search(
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
) -> UtekaSearchResponse:
    """Search Uteka (uteka.ru) for Russian pharmacy catalog prices across chains.

    Returns read-only catalog facts (dosage, release form, pack count, active
    substance, manufacturer, dispensing status and cross-pharmacy price spread) —
    never medical advice or dosing guidance. Aggregator search rows report
    ``min_price_rub``..``max_price_rub`` with ``price_rub=None`` so an "от X ₽"
    minimum is never confused with a single-pharmacy offer; call ``uteka_card``
    for per-chain quotes. Missing prices are ``None``, never ``0``. Zero matches
    is an honest empty result, not an error.

    Full field list and error codes: `guide://uteka/uteka_search`.
    """
    _ = ctx
    clean_query = query.strip()
    if not clean_query:
        raise_tool_error(BadRequestError("query must not be empty"))
    cache_key = ("search", clean_query.lower(), page, limit)

    async def _fetch_and_parse() -> UtekaSearchResponse:
        params: dict[str, Any] = {"query": clean_query}
        if page > 1:
            params["page"] = page - 1  # Uteka search pagination is 0-indexed.
        html = await _fetch_html(f"{SITE_BASE}/search/", params=params, label="uteka_search")
        try:
            items, total, total_min, total_max, warnings = parser.parse_search_html(html)
        except ValueError as exc:
            raise_tool_error(ParserDriftError(f"uteka_search: {exc}", provider="uteka"))
            raise AssertionError("unreachable") from exc  # pragma: no cover

        trimmed = items[:limit]
        if not trimmed:
            if total == 0 or total is None:
                warnings.append("info: Uteka reported 0 matches for this query")
            elif page > 1:
                warnings.append(f"info: page {page} is past the end of results (total={total})")
            else:
                raise_tool_error(
                    ParserDriftError(f"uteka_search: page 1 returned 0 items despite total={total}", provider="uteka")
                )
        else:
            in_stock_rows = [item for item in trimmed if item.in_stock is not False]
            if not in_stock_rows:
                warnings.append("info:all_out_of_stock: Uteka reported all returned items out of stock")
            elif all(item.min_price_rub is None for item in in_stock_rows):
                warnings.append("no_prices: Uteka returned in-stock items with zero readable pharmacy prices")

        meta = MetaOut(
            source="uteka_search", healthy=not R.health_warnings(warnings), warnings=R.bound_warnings(warnings)
        )
        response = UtekaSearchResponse(
            status="success",
            query=clean_query,
            page=page,
            total=total,
            total_min_price_rub=total_min,
            total_max_price_rub=total_max,
            count=len(trimmed),
            items=trimmed,
        )
        response.meta = meta
        return response

    return await _cache.get_or_fetch(cache_key, _fetch_and_parse, cache_if=lambda resp: resp.meta.healthy)


@mcp.tool(
    name="uteka_card",
    title="Uteka Product Card",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def uteka_card(
    product_id_or_url: Annotated[
        str,
        Field(
            description=(
                "Positive numeric Uteka product id (e.g. '381556') or full "
                "https://uteka.ru/product/<slug>-<id>/ URL from uteka_search."
            ),
            min_length=1,
            max_length=400,
        ),
    ],
    offers_limit: Annotated[
        int, Field(description="Maximum pharmacy-chain quotes to return (1..50).", ge=1, le=50)
    ] = 15,
    ctx: Context | None = None,
) -> UtekaCardResponse:
    """Read a Uteka product card with per-chain pharmacy quotes and catalog facts.

    Returns read-only catalog facts (dosage, release form, pack count, active
    substance, manufacturer, dispensing status and per-chain prices) — never
    medical advice. ``partner_offers`` separates multi-branch chain minimums
    (``min_price_rub``, ``price_rub=None``) from verified fixed single-pharmacy
    prices (``has_other_prices=False`` and ``pharmacy_count == 1``). Missing
    prices are ``None``, never ``0``.

    Full field list and error codes: `guide://uteka/uteka_card`.
    """
    _ = ctx
    parsed_input = parser.parse_product_input(product_id_or_url, allowed_hosts=ALLOWED_HOSTS)
    if parsed_input is None:
        raise_tool_error(
            BadRequestError(
                "product_id_or_url must be a positive numeric Uteka id or a https://uteka.ru/product/<slug>-<id>/ URL"
            )
        )
        raise AssertionError("unreachable")  # pragma: no cover

    kind, target = parsed_input
    expected_num_id = target if kind == "id" else target.rsplit("-", 1)[-1]
    cache_key = ("card", kind, target, offers_limit)

    async def _fetch_and_parse() -> UtekaCardResponse:
        url = f"{SITE_BASE}/product/{target}/"
        html = await _fetch_html(
            url,
            label="uteka_card",
            allow_single_product_redirect=(kind == "id"),
        )
        try:
            card, warnings = parser.parse_card_html(html, expected_id=expected_num_id, offers_limit=offers_limit)
        except ValueError as exc:
            raise_tool_error(ParserDriftError(f"uteka_card: {exc}", provider="uteka"))
            raise AssertionError("unreachable") from exc  # pragma: no cover

        card.meta = MetaOut(
            source="uteka_card", healthy=not R.health_warnings(warnings), warnings=R.bound_warnings(warnings)
        )
        return card

    return await _cache.get_or_fetch(cache_key, _fetch_and_parse, cache_if=lambda resp: resp.meta.healthy)


# END_BLOCK_MCP_TOOLS


# START_BLOCK_SELFCHECK
async def uteka_selfcheck(ctx: Context | None = None) -> UtekaSelfcheckResponse:
    """Uncached tri-state drift canary for Uteka (CLI-only — NOT registered as an MCP tool)."""
    _ = ctx
    checks: dict[str, dict[str, Any]] = {}
    query = _settings.selfcheck_query
    first_slug: str | None = None

    try:
        search_html = await _fetch_html(f"{SITE_BASE}/search/", params={"query": query}, label="uteka_selfcheck.search")
        items, total, _tmn, _tmx, _warnings = parser.parse_search_html(search_html)
        R.observe("search", {"items": items})
        identified = len(items)
        priced = sum(1 for item in items if item.min_price_rub is not None)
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
            first_slug = items[0].slug
    except Exception as exc:
        checks["search"] = R.selfcheck_error_entry(exc, baseline=f"query={query!r}")

    if not first_slug:
        checks["card"] = R.selfcheck_entry(
            "inconclusive",
            baseline="chained_from_search",
            reason="skipped",
            notes=["no product slug discovered by search probe"],
        )
    else:
        try:
            card_html = await _fetch_html(f"{SITE_BASE}/product/{first_slug}/", label="uteka_selfcheck.card")
            card, card_warnings = parser.parse_card_html(card_html, offers_limit=10)
            R.observe("card", card)
            card_healthy = not R.health_warnings(card_warnings)
            if not card.title:
                checks["card"] = R.selfcheck_entry(
                    "drift", baseline=first_slug, reason="missing_title", notes=["card has no title"]
                )
            elif card.min_price_rub is None and card.price_rub is None:
                checks["card"] = R.selfcheck_entry(
                    "drift", baseline=first_slug, reason="no_prices", notes=["card has no readable price"]
                )
            elif not card_healthy:
                checks["card"] = R.selfcheck_entry(
                    "drift", baseline=first_slug, reason="unhealthy_card", notes=card_warnings[:3]
                )
            else:
                checks["card"] = R.selfcheck_entry(
                    "healthy",
                    baseline=first_slug,
                    notes=[f"min={card.min_price_rub}, concrete={card.price_rub}, chains={len(card.partner_offers)}"],
                )
        except Exception as exc:
            checks["card"] = R.selfcheck_error_entry(exc, baseline=first_slug)

    summary = R.selfcheck_result("uteka", checks, required=("search", "card"))
    return UtekaSelfcheckResponse(
        status=summary["status"],
        connector="uteka",
        checks={name: UtekaSelfcheckEntry.model_validate(entry) for name, entry in summary["checks"].items()},
        server_version=SERVER_VERSION,
        server_started_at=SERVER_STARTED_AT,
        process_id=os.getpid(),
        config_loaded=True,
        tool_count=2,
    )


# END_BLOCK_SELFCHECK

apply_compact_output_schemas(mcp)
register_reference_resources(mcp)
