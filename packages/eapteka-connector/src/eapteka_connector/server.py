"""EApteka (eapteka.ru) Russian online pharmacy MCP connector.

Reads EApteka's public server-rendered HTML over anonymous paced HTTPS:
  - ``GET https://www.eapteka.ru/search/?q=<query>(&PAGEN_1=<page>)``
  - ``GET https://www.eapteka.ru/goods/id<goods_id>/``

Data-truth invariants:
  - Read-only pharmacy catalog & price facts ONLY — zero medical advice or
    dosing guidance.
  - Excludes navigation ``.bestsellers--item`` decoys from search results.
  - Everyday ``price_rub`` stays separate from conditional ``personal_price_rub``.
  - Missing, zero or out-of-stock prices are ``None``, never ``0``.
  - Only validated healthy responses enter ``_cache`` (R-CACHE-VALIDATED);
    ``eapteka_selfcheck`` bypasses ``_cache``.

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC.
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose read-only EApteka pharmacy search, product cards and CLI-only tri-state selfcheck.
# SCOPE: Anonymous paced HTTPS reads against www.eapteka.ru; strict host/ID validation; validated TTL caching.
# DEPENDS: FastMCP; httpx; mcp_core transport/cache/errors/logging/output_schema/redact/resilience/resources/sources; parser; models_output; settings.
# LINKS: M-EAPTEKA; M-EAPTEKA-PARSER; M-EAPTEKA-MODELS; M-EAPTEKA-SETTINGS; M-HTTP-TIER; M-CACHE; R-NO-FABRICATION; R-NO-PERSONAL-DATA; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; R-NAV-HOSTS.invariant.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _proxy: Resolve EAPTEKA_PROXY or standard HTTPS/ALL proxy env vars.
# _request_raw: Paced, byte-capped HTTP GET with follow_redirects=False and TimeoutException caught before TransportError.
# _fetch_html: Classify HTTP 404/429/3xx/5xx and WAF refusal walls.
# eapteka_search: Search EApteka catalog with PAGEN_1 pagination and nav-decoy exclusion.
# eapteka_card: Fetch EApteka product card facts by positive goods id or eapteka.ru URL.
# eapteka_selfcheck: CLI-only uncached tri-state drift canary gated on R.price_gate; not an MCP tool.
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

from eapteka_connector import parser
from eapteka_connector.models_output import (
    EaptekaCardResponse,
    EaptekaSearchResponse,
    EaptekaSelfcheckEntry,
    EaptekaSelfcheckResponse,
    MetaOut,
)
from eapteka_connector.settings import get_settings

_settings = get_settings()

SERVER_VERSION = "3.1.2"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

SITE_BASE = parser.SITE_BASE
ALLOWED_HOSTS: tuple[str, ...] = BY_NAME["eapteka"].page_hosts if "eapteka" in BY_NAME else parser.DEFAULT_ALLOWED_HOSTS

HEADERS: dict[str, str] = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8",
    "Referer": f"{SITE_BASE}/",
}

mcp = FastMCP(
    name="eapteka-connector",
    version=SERVER_VERSION,
    instructions=(
        "EApteka (eapteka.ru) Russian online pharmacy: read-only catalog search and product "
        "cards (everyday price, dosage, pack count, active substance and manufacturer; never "
        "medical advice). Every tool's full field list and error codes are MCP resources "
        "(`guide://<source>/<tool>`); all error codes together are `marketplace://errors`."
    ),
)

_limiter = RateLimiter(min_gap_s=_settings.min_gap)
_cache: TTLCache[Any] = TTLCache(ttl_s=_settings.cache_ttl, max_entries=128)


# START_BLOCK_HTTP_TRANSPORT
def _proxy() -> str | None:
    return (_settings.proxy.get_secret_value() or "").strip() or proxy_from_env("EAPTEKA_PROXY")


async def _request_raw(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    label: str = "eapteka",
) -> tuple[int, str]:
    target = f"{url}?{urllib.parse.urlencode(params)}" if params else url
    log_event(f"[M-EAPTEKA][HTTP] {label} GET {url}", level=logging.DEBUG, logger_name=__name__)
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
            raise_tool_error(RateLimitedError("eapteka", retry_after_s=exc.retry_after_s))
            raise AssertionError("unreachable") from exc  # pragma: no cover
        except BodyTooLargeError as exc:
            raise_tool_error(TransportDownError(f"{label}: {_redact(str(exc))}", provider="eapteka"))
            raise AssertionError("unreachable") from exc  # pragma: no cover
        except httpx.TimeoutException as exc:
            detail = _redact(str(exc)).strip() or "(timeout)"
            raise_tool_error(UpstreamTimeoutError(f"{label}: {type(exc).__name__}: {detail}", provider="eapteka"))
            raise AssertionError("unreachable") from exc  # pragma: no cover
        except httpx.TransportError as exc:
            detail = _redact(str(exc)).strip() or "(no message)"
            raise_tool_error(TransportDownError(f"{label}: {type(exc).__name__}: {detail}", provider="eapteka"))
            raise AssertionError("unreachable") from exc  # pragma: no cover


async def _fetch_html(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    label: str = "eapteka",
) -> str:
    status, body = await _request_raw(url, params=params, label=label)
    if status == 429:
        host = normalize_host(urllib.parse.urlsplit(url).hostname or "")
        active = host_cooldowns().active(host) if host else None
        raise_tool_error(RateLimitedError("eapteka", retry_after_s=active.remaining_s if active else None))
    if status == 404:
        raise_tool_error(NotFoundError(f"{label}: product not found on EApteka", provider="eapteka"))
    if status != 200:
        raise_tool_error(TransportDownError(f"{label}: upstream HTTP {status}", provider="eapteka", status_code=status))
    if not body.strip():
        raise_tool_error(TransportDownError(f"{label}: empty response body", provider="eapteka"))
    if parser.looks_like_wall_html(body):
        raise_tool_error(
            TransportDownError(f"{label}: EApteka returned a WAF or captcha refusal page", provider="eapteka")
        )
    return body


# END_BLOCK_HTTP_TRANSPORT


# START_BLOCK_MCP_TOOLS
@mcp.tool(
    name="eapteka_search",
    title="EApteka Pharmacy Search",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def eapteka_search(
    query: Annotated[
        str,
        Field(
            description="Product name, active substance (МНН), dosage or pack query (e.g. 'ибупрофен 400').",
            min_length=1,
            max_length=200,
        ),
    ],
    page: Annotated[int, Field(description="1-based result page number.", ge=1, le=50)] = 1,
    limit: Annotated[int, Field(description="Maximum items to return (1..25).", ge=1, le=25)] = 20,
    ctx: Context | None = None,
) -> EaptekaSearchResponse:
    """Search EApteka (eapteka.ru) for Russian online pharmacy catalog prices.

    Returns read-only catalog facts (dosage, pack count, active substance,
    brand, manufacturer, dispensing status, stock and everyday ``price_rub``) —
    never medical advice or dosing guidance. Missing or out-of-stock prices are
    ``None``, never ``0``. Zero matches is an honest empty result, not an error.

    Full field list and error codes: `guide://eapteka/eapteka_search`.
    """
    _ = ctx
    clean_query = query.strip()
    if not clean_query:
        raise_tool_error(BadRequestError("query must not be empty"))
    cache_key = ("search", clean_query.lower(), page, limit)

    async def _fetch_and_parse() -> EaptekaSearchResponse:
        params: dict[str, Any] = {"q": clean_query}
        if page > 1:
            params["PAGEN_1"] = page
        html = await _fetch_html(f"{SITE_BASE}/search/", params=params, label="eapteka_search")
        try:
            items, total, has_next, warnings = parser.parse_search_html(html, page=page)
        except ValueError as exc:
            raise_tool_error(ParserDriftError(f"eapteka_search: {exc}", provider="eapteka"))
            raise AssertionError("unreachable") from exc  # pragma: no cover

        trimmed = items[:limit]
        if not trimmed:
            if total == 0 or total is None:
                warnings.append("info: EApteka reported 0 matches for this query")
            elif page > 1:
                warnings.append(f"info: page {page} is past the end of results (total={total})")
            else:
                raise_tool_error(
                    ParserDriftError(
                        f"eapteka_search: page 1 returned 0 items despite total={total}", provider="eapteka"
                    )
                )
        else:
            in_stock_rows = [item for item in trimmed if item.in_stock is not False]
            if not in_stock_rows:
                warnings.append("info:all_out_of_stock: EApteka reported all returned items out of stock")
            elif all(item.price_rub is None for item in in_stock_rows):
                warnings.append("no_prices: EApteka returned in-stock items with zero readable prices")

        meta = MetaOut(
            source="eapteka_search", healthy=not R.health_warnings(warnings), warnings=R.bound_warnings(warnings)
        )
        response = EaptekaSearchResponse(
            status="success",
            query=clean_query,
            page=page,
            total=total,
            has_next_page=has_next,
            count=len(trimmed),
            items=trimmed,
        )
        response.meta = meta
        return response

    return await _cache.get_or_fetch(cache_key, _fetch_and_parse, cache_if=lambda resp: resp.meta.healthy)


@mcp.tool(
    name="eapteka_card",
    title="EApteka Product Card",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def eapteka_card(
    goods_id_or_url: Annotated[
        str,
        Field(
            description=(
                "Positive numeric EApteka goods id (e.g. '517876', 'id517876') or full "
                "https://www.eapteka.ru/goods/id<id>/ URL."
            ),
            min_length=1,
            max_length=400,
        ),
    ],
    ctx: Context | None = None,
) -> EaptekaCardResponse:
    """Read an EApteka product card with everyday price and catalog facts.

    Returns read-only catalog facts (dosage, pack count, active substance,
    brand, manufacturer, dispensing status, shelf-life label, stock, ratings and
    everyday ``price_rub``) — never medical advice. Conditional loyalty prices
    stay separate in ``personal_price_rub``. Missing prices are ``None``, never ``0``.

    Full field list and error codes: `guide://eapteka/eapteka_card`.
    """
    _ = ctx
    goods_id = parser.parse_goods_input(goods_id_or_url, allowed_hosts=ALLOWED_HOSTS)
    if goods_id is None:
        raise_tool_error(
            BadRequestError(
                "goods_id_or_url must be a positive numeric EApteka id or https://www.eapteka.ru/goods/id<id>/ URL"
            )
        )
        raise AssertionError("unreachable")  # pragma: no cover

    cache_key = ("card", goods_id)

    async def _fetch_and_parse() -> EaptekaCardResponse:
        html = await _fetch_html(f"{SITE_BASE}/goods/id{goods_id}/", label="eapteka_card")
        try:
            card, warnings = parser.parse_card_html(html, expected_id=goods_id)
        except ValueError as exc:
            raise_tool_error(ParserDriftError(f"eapteka_card: {exc}", provider="eapteka"))
            raise AssertionError("unreachable") from exc  # pragma: no cover
        card.meta = MetaOut(
            source="eapteka_card", healthy=not R.health_warnings(warnings), warnings=R.bound_warnings(warnings)
        )
        return card

    return await _cache.get_or_fetch(cache_key, _fetch_and_parse, cache_if=lambda resp: resp.meta.healthy)


# END_BLOCK_MCP_TOOLS


# START_BLOCK_SELFCHECK
async def eapteka_selfcheck(ctx: Context | None = None) -> EaptekaSelfcheckResponse:
    """Uncached tri-state drift canary for EApteka (CLI-only — NOT registered as an MCP tool)."""
    _ = ctx
    checks: dict[str, dict[str, Any]] = {}
    query = _settings.selfcheck_query
    first_id: str | None = None

    try:
        search_html = await _fetch_html(f"{SITE_BASE}/search/", params={"q": query}, label="eapteka_selfcheck.search")
        items, total, _has_next, _warnings = parser.parse_search_html(search_html, page=1)
        R.observe("search", {"items": items})
        identified = len(items)
        priced = sum(1 for item in items if item.price_rub is not None)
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
            first_id = items[0].goods_id
    except Exception as exc:
        checks["search"] = R.selfcheck_error_entry(exc, baseline=f"query={query!r}")

    if not first_id:
        checks["card"] = R.selfcheck_entry(
            "inconclusive",
            baseline="chained_from_search",
            reason="skipped",
            notes=["no goods id discovered by search probe"],
        )
    else:
        try:
            card_html = await _fetch_html(f"{SITE_BASE}/goods/id{first_id}/", label="eapteka_selfcheck.card")
            card, card_warnings = parser.parse_card_html(card_html, expected_id=first_id)
            R.observe("card", card)
            if not card.title:
                checks["card"] = R.selfcheck_entry(
                    "drift", baseline=f"id{first_id}", reason="missing_title", notes=["card has no title"]
                )
            elif card.price_rub is None:
                checks["card"] = R.selfcheck_entry(
                    "drift", baseline=f"id{first_id}", reason="no_prices", notes=["card has no readable price"]
                )
            elif R.health_warnings(card_warnings):
                checks["card"] = R.selfcheck_entry(
                    "drift", baseline=f"id{first_id}", reason="unhealthy_card", notes=card_warnings[:3]
                )
            else:
                checks["card"] = R.selfcheck_entry(
                    "healthy",
                    baseline=f"id{first_id}",
                    notes=[f"price={card.price_rub}, in_stock={card.in_stock}"],
                )
        except Exception as exc:
            checks["card"] = R.selfcheck_error_entry(exc, baseline=f"id{first_id}")

    summary = R.selfcheck_result("eapteka", checks, required=("search", "card"))
    return EaptekaSelfcheckResponse(
        status=summary["status"],
        connector="eapteka",
        checks={name: EaptekaSelfcheckEntry.model_validate(entry) for name, entry in summary["checks"].items()},
        server_version=SERVER_VERSION,
        server_started_at=SERVER_STARTED_AT,
        process_id=os.getpid(),
        config_loaded=True,
        tool_count=2,
    )


# END_BLOCK_SELFCHECK

apply_compact_output_schemas(mcp)
register_reference_resources(mcp)
