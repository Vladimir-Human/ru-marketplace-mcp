"""Globus hypermarket MCP connector.

Globus (``https://www.globus.ru``) serves public Next.js SSR catalog pages
anonymously over plain HTTPS with dehydrated React Query JSON embedded in
``<script id="__NEXT_DATA__">``:
  - ``GET /search?q=<query>&page=<page>&sort=<sort>`` — paginated grocery search
  - ``GET /products/<slug>-<id>`` — product card with brand, EAN, КБЖУ, specs
  - ``GET /products/p-<id>`` — 308 redirect to the canonical product slug

Grocery data-truth guarantees:
  - Everyday single-unit ``price_rub`` NEVER mixes «Мой Глобус» loyalty-card
    prices (``card_price_rub``) or multi-unit bulk tiers (``wholesale_price_rub``
    + ``wholesale_min_qty``).
  - Weighted produce (per ``1 кг``) and deli cuts (per ``100 г``) expose
    explicit ``package_type``, ``price_unit``, ``unit_price_rub``, and
    ``min_order_qty`` so per-100g pricing never masquerades as a whole pack.
  - Missing, zero, or unparseable prices are always ``None`` (never ``0``).

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC.
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose read-only Globus grocery search, product cards and CLI-only tri-state selfcheck over anonymous HTTPS.
# SCOPE: Shared http_tier GETs with HostCooldowns, strict host/ID/redirect validation, R-CACHE-VALIDATED, FastMCP wiring.
# DEPENDS: FastMCP; httpx; mcp_core transport/cache/errors/logging/output_schema/redact/resilience/resources/sources; parser; models_output; settings.
# LINKS: M-GLOBUS; M-GLOBUS-PARSER; M-GLOBUS-MODELS; M-GLOBUS-SETTINGS; M-HTTP-TIER; M-CACHE; R-NO-FABRICATION; R-COMPARE-CONDITIONAL-PRICE; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; R-NAV-HOSTS.invariant.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _proxy: Resolve GLOBUS_PROXY or standard HTTPS/ALL proxy env vars.
# _looks_like_wall_html: Detect anti-bot HTML refusal pages when __NEXT_DATA__ is absent.
# _fetch_raw: Bounded, paced GET via mcp_core.transport.http_tier.get_text_with_retries (HostCooldowns aware).
# _fetch_page_html: Classify HTTP refusals, 404s, rate limits and wall pages on SSR fetches.
# _fetch_card_html: Fetch product card HTML, resolving bare IDs through one validated same-host 308 redirect.
# globus_search: Search Globus groceries with regular vs loyalty-card/bulk separation and unit pricing.
# globus_card: Read one Globus product card (specs, EAN, nutrition, separated regular/card/bulk prices).
# _selfcheck_search_probe / _selfcheck_card_probe / globus_selfcheck: Uncached CLI-only tri-state drift canary.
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

from globus_connector import parser
from globus_connector.models_output import (
    GlobusCardResponse,
    GlobusSearchResponse,
    GlobusSelfcheckEntry,
    GlobusSelfcheckResponse,
    MetaOut,
)
from globus_connector.settings import get_settings

_settings = get_settings()

SERVER_VERSION = "2.12.0"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

SITE_BASE = parser.SITE_BASE
ALLOWED_HOSTS: tuple[str, ...] = BY_NAME["globus"].page_hosts if "globus" in BY_NAME else parser.DEFAULT_ALLOWED_HOSTS

HEADERS: dict[str, str] = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8",
}

_WALL_MARKERS: tuple[str, ...] = (
    "servicepipe",
    "xpvnsulc",
    "exhkqyad",
    "ddos-guard",
    "smartcaptcha",
    "qrator",
    "доступ ограничен",
    "access denied",
    "проверка браузера",
)

mcp = FastMCP(
    name="globus-connector",
    version=SERVER_VERSION,
    instructions=(
        "Globus Russian hypermarket groceries: anonymous HTTPS search and product cards with "
        "everyday single-unit price_rub separated from 'Мой Глобус' card and bulk-tier prices, "
        "plus explicit unit/weight/volume fields. Full field lists and error codes live in "
        "`guide://globus/<tool>` and `marketplace://errors`."
    ),
)

_limiter = RateLimiter(min_gap_s=_settings.min_gap)
_cache: TTLCache[Any] = TTLCache(ttl_s=_settings.cache_ttl, max_entries=128)


# START_BLOCK_HTTP_TRANSPORT
def _proxy() -> str | None:
    return (_settings.proxy.get_secret_value() or "").strip() or proxy_from_env("GLOBUS_PROXY")


def _looks_like_wall_html(body: str) -> bool:
    if parser._NEXT_DATA_MARKER in body:
        return False
    head = body.lstrip()[:3000].lower()
    return any(marker in head for marker in _WALL_MARKERS)


# START_CONTRACT: _fetch_raw
# PURPOSE: Send one paced, byte-capped GET through shared http_tier with HostCooldowns and typed timeout/transport errors.
# INPUTS: Full URL on Globus and diagnostic label.
# OUTPUTS: Tuple of (status_code, response_text).
# SIDE_EFFECTS: Network I/O via httpx AsyncClient; updates HostCooldowns; never retries 429/4xx.
# END_CONTRACT: _fetch_raw
async def _fetch_raw(url: str, *, label: str = "globus") -> tuple[int, str]:
    client = build_client(timeout_s=_settings.timeout, headers=dict(HEADERS), proxy=_proxy(), follow_redirects=False)
    log_event(f"[M-GLOBUS][HTTP] {label} GET {url}", level=logging.DEBUG, logger_name=__name__)
    async with client:
        try:
            return await get_text_with_retries(
                client,
                url,
                max_bytes=_settings.max_body_bytes,
                retries=_settings.net_retries,
                backoff_s=_settings.net_backoff_s,
                limiter=_limiter,
                default_429_cooldown_s=60.0,
            )
        except RateLimitedError as exc:
            raise_tool_error(exc)
            raise AssertionError("unreachable") from exc  # pragma: no cover
        except BodyTooLargeError as exc:
            raise_tool_error(TransportDownError(f"{label}: {_redact(str(exc))}", provider="globus"))
            raise AssertionError("unreachable") from exc  # pragma: no cover
        except httpx.TimeoutException as exc:
            detail = _redact(str(exc)).strip() or "(timeout)"
            raise_tool_error(UpstreamTimeoutError(f"{label}: {type(exc).__name__}: {detail}", provider="globus"))
            raise AssertionError("unreachable") from exc  # pragma: no cover
        except httpx.TransportError as exc:
            detail = _redact(str(exc)).strip() or "(no message)"
            raise_tool_error(TransportDownError(f"{label}: {type(exc).__name__}: {detail}", provider="globus"))
            raise AssertionError("unreachable") from exc  # pragma: no cover


async def _fetch_page_html(url: str, *, label: str) -> str:
    status, body = await _fetch_raw(url, label=label)
    if status == 429:
        raise_tool_error(RateLimitedError("globus"))
    if status == 404:
        raise_tool_error(NotFoundError(f"{label}: resource not found on Globus", provider="globus"))
    if status != 200:
        raise_tool_error(TransportDownError(f"{label}: upstream HTTP {status}", provider="globus", status_code=status))
    if not body.strip():
        raise_tool_error(TransportDownError(f"{label}: empty response body", provider="globus"))
    if _looks_like_wall_html(body):
        raise_tool_error(
            TransportDownError(f"{label}: Globus returned an anti-bot wall instead of catalog HTML", provider="globus")
        )
    return body


async def _fetch_card_html(kind: str, target: str, *, label: str) -> tuple[str, str]:
    """Fetch product card HTML, resolving bare IDs through at most one validated same-host redirect."""
    if kind == "path":
        url = f"{SITE_BASE}{target}"
        return await _fetch_page_html(url, label=label), url

    short_url = f"{SITE_BASE}/products/p-{target}"
    status, body = await _fetch_raw(short_url, label=f"{label}.resolve")
    if status == 429:
        raise_tool_error(RateLimitedError("globus"))
    if status == 404:
        raise_tool_error(NotFoundError(f"{label}: product {target!r} not found on Globus", provider="globus"))
    if status == 200 and body.strip() and not _looks_like_wall_html(body):
        return body, short_url
    if status in (301, 302, 307, 308):
        resolved = parser.validate_redirect_path(body.strip(), expected_id=target, allowed_hosts=ALLOWED_HOSTS)
        if resolved is None:
            raise_tool_error(
                TransportDownError(
                    f"{label}: Globus redirect target failed host/path validation",
                    provider="globus",
                    status_code=status,
                )
            )
            raise AssertionError("unreachable") from None  # pragma: no cover
        canonical_url = f"{SITE_BASE}{resolved}"
        return await _fetch_page_html(canonical_url, label=label), canonical_url
    raise_tool_error(TransportDownError(f"{label}: upstream HTTP {status}", provider="globus", status_code=status))
    raise AssertionError("unreachable")  # pragma: no cover


# END_BLOCK_HTTP_TRANSPORT


# START_BLOCK_MCP_TOOLS
def _build_search_url(query: str, *, page: int, sort_key: str) -> str:
    params: dict[str, str] = {"q": query}
    if page > 1:
        params["page"] = str(page)
    if sort_key != "default":
        params["sort"] = sort_key
    return f"{SITE_BASE}/search?{urllib.parse.urlencode(params)}"


@mcp.tool(
    name="globus_search",
    title="Globus Grocery Search",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def globus_search(
    query: Annotated[
        str,
        Field(
            description="Russian grocery search text (e.g. 'молоко 3.2%', 'сыр российский').",
            min_length=1,
            max_length=200,
        ),
    ],
    page: Annotated[
        int, Field(description="1-based result page number (up to 40 items/page upstream).", ge=1, le=50)
    ] = 1,
    limit: Annotated[int, Field(description="Maximum items to return (1..40).", ge=1, le=40)] = 20,
    sort: Annotated[str, Field(description="Sort order: default (relevance), price_asc, or price_desc.")] = "default",
    ctx: Context | None = None,
) -> GlobusSearchResponse:
    """Search Globus hypermarket groceries over anonymous HTTPS (default Moscow/MO online store).

    ``price_rub`` is always the everyday single-unit price without a loyalty card.
    «Мой Глобус» card discounts stay in ``card_price_rub`` and bulk tiers («от N шт»)
    stay in ``wholesale_price_rub`` / ``wholesale_min_qty``. Check ``price_unit``
    (``1 шт``, ``1 кг``, ``100 г``) and ``unit_price_rub`` on weighted items. Missing
    prices are ``None``, never ``0``. Titles are untrusted catalog text.

    Full field list and error codes: `guide://globus/globus_search`.
    """
    _ = ctx
    clean_query = query.strip()
    if not clean_query:
        raise_tool_error(BadRequestError("query must not be empty"))
    sort_key = parser.SORT_OPTIONS.get(sort.strip().lower())
    if sort_key is None:
        raise_tool_error(BadRequestError(f"unsupported sort {sort!r}; expected one of: default, price_asc, price_desc"))

    cache_key = ("search", clean_query.lower(), page, limit, sort_key)

    async def _fetch_and_parse() -> GlobusSearchResponse:
        url = _build_search_url(clean_query, page=page, sort_key=sort_key)
        html = await _fetch_page_html(url, label="globus_search")
        try:
            items, total, total_pages, store_id, warnings = parser.parse_search_html(html)
        except ValueError as exc:
            raise_tool_error(ParserDriftError(f"globus_search: {exc}", provider="globus"))
            raise AssertionError("unreachable") from exc  # pragma: no cover

        trimmed = items[:limit]
        if not trimmed:
            if total == 0 or total is None:
                warnings.append("info:no_results: Globus reported 0 matches for this query")
            elif page > 1 and (total_pages is None or page > total_pages):
                warnings.append(f"info:page_out_of_range: page {page} exceeds available pages (total={total})")
            else:
                raise_tool_error(
                    ParserDriftError(
                        f"globus_search: page {page} returned 0 items despite total={total}",
                        provider="globus",
                    )
                )
        else:
            warnings.extend(R.validate_items(trimmed, require_title=True))
            in_stock_items = [item for item in trimmed if item.in_stock is not False]
            if not in_stock_items:
                warnings.append("info:all_out_of_stock: all returned Globus items are out of stock")
            elif all(item.price_rub is None for item in in_stock_items):
                warnings.append("no_prices: Globus returned in-stock items with zero readable everyday prices")

        meta = MetaOut(
            source="globus_search", healthy=not R.health_warnings(warnings), warnings=R.bound_warnings(warnings)
        )
        return GlobusSearchResponse(
            status="success",
            query=clean_query,
            store_id=store_id,
            page=page,
            total_pages=total_pages,
            sort=sort_key,
            total=total,
            count=len(trimmed),
            items=trimmed,
            _meta=meta,
        )

    return await _cache.get_or_fetch(cache_key, _fetch_and_parse, cache_if=lambda resp: resp.meta.healthy)


@mcp.tool(
    name="globus_card",
    title="Globus Product Card",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def globus_card(
    product_id_or_url: Annotated[
        str,
        Field(
            description=(
                "Globus product id (e.g. '713696_ST', '549855_KG', or zero-padded form) "
                "or a full https://www.globus.ru/products/<slug> URL."
            ),
            min_length=1,
            max_length=400,
        ),
    ],
    ctx: Context | None = None,
) -> GlobusCardResponse:
    """Read one Globus product card with brand, EAN, КБЖУ nutrition, specs and separated prices.

    ``price_rub`` is always the everyday single-unit price without a loyalty card
    (``card_price_rub`` and ``wholesale_price_rub`` stay separate). Missing prices
    are ``None``, never ``0``. Globus does not publish buyer reviews on product pages.
    Product descriptions and ingredient text are untrusted data.

    Full field list and error codes: `guide://globus/globus_card`.
    """
    _ = ctx
    parsed_input = parser.parse_product_input(product_id_or_url, allowed_hosts=ALLOWED_HOSTS)
    if parsed_input is None:
        raise_tool_error(
            BadRequestError(
                "product_id_or_url must be a Globus id (<digits>_ST or <digits>_KG) "
                "or a https://www.globus.ru/products/<slug> URL"
            )
        )
        raise AssertionError("unreachable")  # pragma: no cover

    kind, target = parsed_input
    cache_key = ("card", kind, target.lower())

    async def _fetch_and_parse() -> GlobusCardResponse:
        html, final_url = await _fetch_card_html(kind, target, label="globus_card")
        try:
            card, warnings = parser.parse_card_html(html, fallback_url=final_url)
        except ValueError as exc:
            raise_tool_error(ParserDriftError(f"globus_card: {exc}", provider="globus"))
            raise AssertionError("unreachable") from exc  # pragma: no cover
        if kind == "id" and card.product_id != target:
            raise_tool_error(
                ParserDriftError(
                    f"globus_card: requested id {target!r} resolved to mismatched product_id {card.product_id!r}",
                    provider="globus",
                )
            )
        warnings.extend(R.validate_offer(card.model_dump(by_alias=True, exclude={"meta"}), require_title=True))
        card.meta = MetaOut(
            source="globus_card", healthy=not R.health_warnings(warnings), warnings=R.bound_warnings(warnings)
        )
        return card

    return await _cache.get_or_fetch(cache_key, _fetch_and_parse, cache_if=lambda resp: resp.meta.healthy)


# END_BLOCK_MCP_TOOLS


# START_BLOCK_SELFCHECK
async def _selfcheck_search_probe(query: str) -> tuple[dict[str, Any], tuple[str, str] | None]:
    """Run the live uncached Globus search probe and return ``(entry, first_card_target)``."""
    baseline = f"query={query!r}"
    try:
        html = await _fetch_page_html(
            _build_search_url(query, page=1, sort_key="default"), label="globus_selfcheck.search"
        )
        items, total, _total_pages, store_id, warnings = parser.parse_search_html(html)
        warnings.extend(R.validate_items(items, require_title=True))
        identified = len(items)
        priced = sum(1 for item in items if item.price_rub is not None)
        gate = R.price_gate(identified, priced)
        blocking = R.health_warnings(warnings)
        if identified == 0:
            return (
                R.selfcheck_entry(
                    "drift", baseline=baseline, reason="empty_search", notes=[f"0 items parsed (total={total})"]
                ),
                None,
            )
        if gate is not None:
            return (
                R.selfcheck_entry(
                    "drift",
                    baseline=baseline,
                    reason=gate,
                    notes=[f"{identified} items parsed, 0 with everyday prices"],
                    identified=identified,
                    priced=priced,
                ),
                None,
            )
        if blocking:
            return (
                R.selfcheck_entry(
                    "drift",
                    baseline=baseline,
                    reason="unhealthy_parse",
                    notes=blocking[:4],
                    identified=identified,
                    priced=priced,
                ),
                None,
            )
        first = items[0]
        target = parser.parse_product_input(first.url or first.product_id, allowed_hosts=ALLOWED_HOSTS)
        return (
            R.selfcheck_entry(
                "healthy",
                baseline=baseline,
                notes=[f"{identified} items ({priced} priced, total={total}, store={store_id})"],
                identified=identified,
                priced=priced,
            ),
            target,
        )
    except Exception as exc:
        return R.selfcheck_error_entry(exc, baseline=baseline), None


async def _selfcheck_card_probe(target_pair: tuple[str, str] | None) -> dict[str, Any]:
    """Run the chained live uncached Globus product card probe."""
    if target_pair is None:
        return R.selfcheck_entry(
            "inconclusive",
            baseline="chained_from_search",
            reason="skipped",
            notes=["no product target discovered by search probe"],
        )
    kind, target = target_pair
    try:
        card_html, final_url = await _fetch_card_html(kind, target, label="globus_selfcheck.card")
        card, card_warnings = parser.parse_card_html(card_html, fallback_url=final_url)
        if kind == "id" and card.product_id != target:
            return R.selfcheck_entry(
                "drift",
                baseline=target,
                reason="id_mismatch",
                notes=[f"expected {target}, got {card.product_id}"],
            )
        card_warnings.extend(R.validate_offer(card.model_dump(by_alias=True, exclude={"meta"}), require_title=True))
        blocking = R.health_warnings(card_warnings)
        if not card.title:
            return R.selfcheck_entry("drift", baseline=target, reason="missing_title", notes=["card has no title"])
        if card.price_rub is None and card.in_stock is not False:
            return R.selfcheck_entry(
                "drift",
                baseline=target,
                reason="no_prices",
                notes=["no everyday price parsed on card", *card_warnings[:2]],
            )
        if blocking:
            return R.selfcheck_entry("drift", baseline=target, reason="unhealthy_parse", notes=blocking[:4])
        return R.selfcheck_entry(
            "healthy",
            baseline=target,
            notes=[
                f"id={card.product_id}, price_rub={card.price_rub}, card_price_rub={card.card_price_rub}, "
                f"unit={card.price_unit}"
            ],
        )
    except Exception as exc:
        return R.selfcheck_error_entry(exc, baseline=target)


async def globus_selfcheck(ctx: Context | None = None) -> GlobusSelfcheckResponse:
    """Tri-state drift canary for Globus (CLI-only, uncached — NOT registered as an MCP tool).

    Verifies live SSR search (gated on readable everyday prices via ``R.price_gate`` and
    zero health warnings) and chains the first discovered product into a live card probe.
    """
    _ = ctx
    search_entry, first_target = await _selfcheck_search_probe(_settings.selfcheck_query)
    card_entry = await _selfcheck_card_probe(first_target)
    checks = {"search": search_entry, "card": card_entry}
    summary = R.selfcheck_result("globus", checks, required=("search", "card"))
    return GlobusSelfcheckResponse(
        status=summary["status"],
        connector="globus",
        checks={name: GlobusSelfcheckEntry.model_validate(entry) for name, entry in summary["checks"].items()},
        server_version=SERVER_VERSION,
        server_started_at=SERVER_STARTED_AT,
        process_id=os.getpid(),
        config_loaded=True,
        tool_count=2,
    )


# END_BLOCK_SELFCHECK

apply_compact_output_schemas(mcp)
register_reference_resources(mcp)
