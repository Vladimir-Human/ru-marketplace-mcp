"""Lemana PRO (lemanapro.ru) MCP connector.

Anonymous HTTPS requests to ``lemanapro.ru`` receive HTTP 401 QRATOR proof-of-work
(``/__qrator/qauth.js``, verified live 2026-12-04). Every read here runs inside the
operator's own Chrome over CDP via ``mcp_core.kit.render_json``, extracts structured
``window.INITIAL_STATE`` JSON via ``JSON.stringify(...)``, and raises
``ChallengeRequiredError`` whenever QRATOR asks for human intervention.

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC.
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose read-only Lemana PRO DIY search, product cards, and CLI-only tri-state selfcheck over Chrome CDP.
# SCOPE: Paced CDP browser rendering, host_cooldowns propagation, validated TTL cache, QRATOR wall detection, and FastMCP wiring.
# DEPENDS: FastMCP; mcp_core CDP/cache/errors/kit/logging/output_schema/pacing/redact/resilience/resources; extract; models_output; settings.
# LINKS: M-LEMANAPRO; M-KIT; M-DOM; M-PACING; M-CACHE; R-LEMANAPRO-CONNECTOR; R-NO-FABRICATION; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; R-NAV-HOSTS.invariant; R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _polite_wait: Enforce Lemana PRO's live pacing gap via mcp_core.kit.polite_wait.
# _cdp_render: Check host_cooldowns, render over CDP via mcp_core.kit.render_json, and propagate 429/success.
# _reject_qrator_wall: Invalidate cached walls and raise ChallengeRequiredError(qrator).
# _search_warnings/_card_warnings: Compute health and info warnings (all-OOS stays healthy=True).
# _run_search/_run_card: Shared tool and uncached selfcheck execution paths.
# lemanapro_search: MCP tool searching Lemana PRO over CDP.
# lemanapro_card: MCP tool reading one Lemana PRO card via safe /product/p-<id>/ URL.
# lemanapro_selfcheck: CLI-only tri-state drift canary bypassing cache; never an MCP tool.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import datetime
import os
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
from mcp_core.kit import polite_wait, render_json
from mcp_core.logging import log_event
from mcp_core.output_schema import apply_compact_output_schemas
from mcp_core.pacing import Pacer, host_cooldowns
from mcp_core.redact import redact_error_text as _redact
from mcp_core.resources import register_reference_resources
from mcp_core.transport.chrome_cdp import NavBlocked
from pydantic import Field

from lemanapro_connector import extract
from lemanapro_connector.models_output import (
    LemanaproCardResponse,
    LemanaproProduct,
    LemanaproSearchResponse,
    LemanaproSelfcheckEntry,
    LemanaproSelfcheckResponse,
    LemanaproSpec,
    MetaOut,
)
from lemanapro_connector.settings import get_settings

# START_BLOCK_RUNTIME_STATE
_settings = get_settings()

SERVER_VERSION = "2.12.0"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

ALLOWED_HOSTS = extract.ALLOWED_HOSTS
FETCH_HOST = "lemanapro.ru"
DEFAULT_429_COOLDOWN_S = 30.0
MAX_BODY_BYTES = _settings.max_body_bytes
_min_gap = _settings.min_gap

_SEARCH_EXTRACT_JS = extract.SEARCH_EXTRACT_JS
_CARD_EXTRACT_JS = extract.CARD_EXTRACT_JS

SortOption = Literal["default", "price_asc", "price_desc", "rating", "discount"]

mcp = FastMCP(
    name="lemanapro-connector",
    version=SERVER_VERSION,
    instructions=(
        "Lemana PRO (lemanapro.ru) DIY & building materials catalog: search and product cards over Chrome CDP "
        "(QRATOR blocks anonymous HTTPS). Every tool's full field list and error codes are MCP resources "
        "(`guide://<source>/<tool>`); all error codes together are `marketplace://errors`."
    ),
)

_cache: TTLCache[Any] = TTLCache(ttl_s=_settings.cache_ttl, max_entries=128)
_pacer = Pacer(_min_gap)
_cdp_lock = asyncio.Lock()
# END_BLOCK_RUNTIME_STATE


# START_BLOCK_TRANSPORT_AND_GUARDS
async def _polite_wait() -> None:
    """Space Lemana PRO navigations out via ``_min_gap`` (kept as a module seam)."""
    await polite_wait(_pacer, _min_gap)


def _check_cooldown() -> None:
    active = host_cooldowns().active_for_hosts(ALLOWED_HOSTS, source="lemanapro")
    if active is not None:
        raise_tool_error(RateLimitedError("lemanapro", retry_after_s=active.remaining_s))


def _record_success() -> None:
    _pacer.record_success()
    host_cooldowns().clear(FETCH_HOST)
    host_cooldowns().clear_source("lemanapro")


def _reject_qrator_wall(payload: dict[str, Any], cache_key: str) -> None:
    if extract.is_qrator_wall(payload):
        _cache.invalidate(cache_key)
        _pacer.record_refusal()
        raise_tool_error(
            ChallengeRequiredError(
                "Lemana PRO requires user action: open https://lemanapro.ru/ in the scraping-profile "
                "Chrome, pass the QRATOR check, then retry.",
                provider="lemanapro",
                challenge_type="qrator",
            )
        )


def _raise_nav_blocked(exc: NavBlocked, *, allow_not_found: bool = False) -> None:
    if allow_not_found and exc.status == 404:
        raise_tool_error(NotFoundError("Lemana PRO product card not found (HTTP 404).", provider="lemanapro"))
    if exc.status == 429:
        _pacer.record_refusal()
        host_cooldowns().record(FETCH_HOST, DEFAULT_429_COOLDOWN_S, reason="rate_limited", status_code=429)
        raise_tool_error(RateLimitedError("lemanapro", retry_after_s=DEFAULT_429_COOLDOWN_S))
    _pacer.record_refusal()
    if exc.status == 401:
        raise_tool_error(
            ChallengeRequiredError(
                "Lemana PRO returned HTTP 401 QRATOR challenge. Open https://lemanapro.ru/ in Chrome, "
                "let the check clear, then retry.",
                provider="lemanapro",
                challenge_type="qrator",
            )
        )
    raise_tool_error(
        TransportDownError(
            f"Lemana PRO navigation blocked (HTTP {exc.status}). Open https://lemanapro.ru/ in Chrome and retry.",
            provider="lemanapro",
            status_code=exc.status,
        )
    )


async def _cdp_render(url: str, extract_js: str, wait_ms: int, ctx: Context | None) -> dict[str, Any]:
    """Check host_cooldowns, open ``url`` in Chrome over CDP, and parse JSON.stringify payload."""
    _ = ctx
    _check_cooldown()
    try:
        return await render_json(
            url,
            extract_js,
            wait_ms,
            lock=_cdp_lock,
            allowed_hosts=ALLOWED_HOSTS,
            wait=_polite_wait,
            max_body_bytes=MAX_BODY_BYTES,
            evaluate_timeout=_settings.timeout,
        )
    except TimeoutError as exc:
        raise_tool_error(UpstreamTimeoutError(f"Lemana PRO CDP render timed out: {exc}", provider="lemanapro"))
        raise AssertionError("unreachable") from exc  # pragma: no cover


# END_BLOCK_TRANSPORT_AND_GUARDS


# START_BLOCK_VALIDATED_CACHE
def _to_product(row: dict[str, Any]) -> LemanaproProduct:
    return LemanaproProduct(
        product_id=row["product_id"],
        title=row["title"],
        brand=row["brand"],
        price_rub=row["price_rub"],
        price_unit=row["price_unit"],
        old_price_rub=row["old_price_rub"],
        discount_percent=row["discount_percent"],
        secondary_price_rub=row["secondary_price_rub"],
        secondary_price_unit=row["secondary_price_unit"],
        secondary_old_price_rub=row["secondary_old_price_rub"],
        club_price_rub=row["club_price_rub"],
        rating=row["rating"],
        review_count=row["review_count"],
        in_stock=row["in_stock"],
        url=row["url"],
        image=row["image"],
    )


def _search_warnings(payload: Any, items: list[LemanaproProduct], query_text: str) -> list[str]:
    warnings: list[str] = []
    if not items:
        warnings.append(f"info:no_results: Lemana PRO found nothing for {query_text!r}")
        return warnings
    drift = R.shape_drift_warning(payload, extract.SEARCH_REQUIRED_FAMILIES, source="lemanapro_search")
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
        warnings.append("info:all_out_of_stock: every matching Lemana PRO item is currently unavailable")
    elif all(item.price_rub is None for item in in_stock_items):
        if all(item.club_price_rub is not None for item in in_stock_items):
            warnings.append("info:card_price_only: in-stock items carry only conditional Pro/club prices")
        else:
            warnings.append("no_prices_on_page: every in-stock item lacks a readable price — likely state drift")
    return warnings


def _card_warnings(parsed: dict[str, Any]) -> list[str]:
    warnings: list[str] = []
    card_only = (
        parsed["in_stock"] is not False and parsed["price_rub"] is None and parsed.get("club_price_rub") is not None
    )
    if parsed["in_stock"] is False:
        warnings.append("info:out_of_stock: product is currently unavailable on Lemana PRO (price_rub is null)")
    elif parsed["price_rub"] is None:
        if card_only:
            warnings.append("info:card_price_only: card carries only a conditional Pro/club price (price_rub is null)")
        else:
            warnings.append("no_price: in-stock product carries no readable price on Lemana PRO")
    offer_check = {**parsed, "price_rub": parsed["club_price_rub"]} if card_only else parsed
    warnings.extend(R.validate_offer(offer_check, require_title=True))
    return warnings


# END_BLOCK_VALIDATED_CACHE


# START_BLOCK_MCP_TOOLS
async def _run_search(
    query: str,
    *,
    page: int,
    limit: int,
    sort: SortOption,
    use_cache: bool,
    ctx: Context | None,
) -> LemanaproSearchResponse:
    cleaned = (query or "").strip()
    if len(cleaned) < 2:
        raise_tool_error(BadRequestError("query must be at least 2 non-space characters"))
    if sort not in extract._SORT_IDS:
        raise_tool_error(
            BadRequestError(f"invalid sort {sort!r}: expected default, price_asc, price_desc, rating, or discount")
        )

    url = extract.build_search_url(cleaned, page=page, sort=sort)
    cache_key = f"search:{url}:{limit}"
    log_event("lemanapro_search.start", query=cleaned[:60], page=page, sort=sort)
    try:
        cached = False
        payload: dict[str, Any]
        if use_cache and (hit := _cache.get(cache_key)) is not None:
            payload, tier, cached = hit, "cache", True
        else:
            try:
                payload = await _cdp_render(url, _SEARCH_EXTRACT_JS, _settings.wait_ms, ctx)
            except NavBlocked as exc:
                _raise_nav_blocked(exc)
            tier = "cdp"

        _reject_qrator_wall(payload, cache_key)
        try:
            parsed = extract.parse_search_payload(payload)
        except ValueError as exc:
            _cache.invalidate(cache_key)
            raise_tool_error(ParserDriftError(f"lemanapro_search: {exc}", provider="lemanapro"))
            raise AssertionError("unreachable") from exc  # pragma: no cover

        total = parsed["total_available"]
        if (
            page == 1
            and not parsed["items"]
            and ((total is not None and total > 0) or (total is None and not parsed["empty_notice"]))
        ):
            _cache.invalidate(cache_key)
            raise_tool_error(
                ParserDriftError(
                    f"lemanapro_search: page 1 returned 0 items without empty notice (total_count={total})",
                    provider="lemanapro",
                )
            )
        if tier == "cdp":
            _record_success()

        items = [_to_product(row) for row in parsed["items"][:limit]]
        warnings = _search_warnings(payload, items, cleaned)
        has_next = bool(items) and total is not None and ((page - 1) * 30 + len(items)) < total
        healthy = not R.health_warnings(warnings)

        if tier == "cdp" and use_cache and healthy:
            _cache.set(cache_key, payload)

        log_event("lemanapro_search.done", query=cleaned[:60], returned=len(items), total=total, cached=cached)
        return LemanaproSearchResponse(
            query=cleaned,
            sort=sort,
            page=page,
            tier_used=tier,
            total_available=total,
            has_next_page=has_next,
            returned=len(items),
            items=items,
            meta=MetaOut(
                source="lemanapro_search",
                healthy=healthy,
                warnings=R.bound_warnings(warnings),
                cached=cached,
            ),
        )
    except ToolError:
        raise
    except Exception as exc:
        log_event("lemanapro_search.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"lemanapro_search failed: {exc}"), provider="lemanapro")


async def _run_card(product_id_or_url: str, *, use_cache: bool, ctx: Context | None) -> LemanaproCardResponse:
    product_id = extract.extract_product_id(product_id_or_url)
    if not product_id:
        raise_tool_error(
            BadRequestError(
                f"invalid product_id_or_url {product_id_or_url!r}: expected numeric Lemana PRO article (6..12 digits) "
                "or https://lemanapro.ru/product/...-<id>/ URL"
            )
        )

    url = extract.build_card_url(product_id)
    cache_key = f"card:{product_id}"
    log_event("lemanapro_card.start", product_id=product_id)
    try:
        cached = False
        payload: dict[str, Any]
        if use_cache and (hit := _cache.get(cache_key)) is not None:
            payload, tier, cached = hit, "cache", True
        else:
            try:
                payload = await _cdp_render(url, _CARD_EXTRACT_JS, _settings.wait_ms, ctx)
            except NavBlocked as exc:
                _raise_nav_blocked(exc, allow_not_found=True)
            tier = "cdp"

        _reject_qrator_wall(payload, cache_key)
        try:
            parsed = extract.parse_card_payload(payload, requested_id=product_id, fallback_url=url)
        except ValueError as exc:
            _cache.invalidate(cache_key)
            raise_tool_error(ParserDriftError(f"lemanapro_card: {exc}", provider="lemanapro"))
            raise AssertionError("unreachable") from exc  # pragma: no cover
        if tier == "cdp":
            _record_success()

        if parsed["status"] == "not_found":
            _cache.invalidate(cache_key)
            raise_tool_error(NotFoundError(f"Lemana PRO product {product_id} was not found.", provider="lemanapro"))

        warnings = _card_warnings(parsed)
        healthy = not R.health_warnings(warnings)
        if tier == "cdp" and use_cache and healthy:
            _cache.set(cache_key, payload)

        log_event(
            "lemanapro_card.done",
            product_id=product_id,
            price=parsed["price_rub"],
            in_stock=parsed["in_stock"],
            cached=cached,
        )
        return LemanaproCardResponse(
            product_id=parsed["product_id"],
            title=parsed["title"],
            brand=parsed["brand"],
            price_rub=parsed["price_rub"],
            price_unit=parsed["price_unit"],
            old_price_rub=parsed["old_price_rub"],
            discount_percent=parsed["discount_percent"],
            secondary_price_rub=parsed["secondary_price_rub"],
            secondary_price_unit=parsed["secondary_price_unit"],
            secondary_old_price_rub=parsed["secondary_old_price_rub"],
            club_price_rub=parsed["club_price_rub"],
            rating=parsed["rating"],
            review_count=parsed["review_count"],
            in_stock=parsed["in_stock"],
            description=parsed["description"],
            specs=[LemanaproSpec(**s) for s in parsed.get("specs", [])],
            url=parsed["url"],
            image=parsed["image"],
            tier_used=tier,
            meta=MetaOut(
                source="lemanapro_card",
                healthy=healthy,
                warnings=R.bound_warnings(warnings),
                cached=cached,
            ),
        )
    except ToolError:
        raise
    except Exception as exc:
        log_event("lemanapro_card.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"lemanapro_card failed: {exc}"), provider="lemanapro")


@mcp.tool(
    name="lemanapro_search",
    title="Lemana PRO DIY Search",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def lemanapro_search(
    query: Annotated[
        str,
        Field(
            min_length=2, max_length=200, description="DIY or building materials query, e.g. 'шуруповерт' or 'ламинат'."
        ),
    ],
    page: Annotated[int, Field(default=1, ge=1, le=20, description="1-based page number.")] = 1,
    limit: Annotated[int, Field(default=12, ge=1, le=48, description="Maximum items to return from this page.")] = 12,
    sort: Annotated[
        SortOption,
        Field(
            default="default", description="Sort order: 'default', 'price_asc', 'price_desc', 'rating', or 'discount'."
        ),
    ] = "default",
    ctx: Context | None = None,
) -> LemanaproSearchResponse:
    """Search Lemana PRO (lemanapro.ru) DIY & building materials catalog via Chrome CDP.

    Returns primary everyday price_rub with explicit selling unit (price_unit: 'шт.', 'м²', 'уп.')
    and separate secondary_price_rub / secondary_price_unit (e.g. box price in 'кор.' alongside
    per-m² price for flooring). Missing or unavailable prices are None — never 0; Pro/club prices
    stay separate. Zero matches returns healthy=True with an info:no_results note.

    Full field list and error codes: `guide://lemanapro/lemanapro_search`.
    """
    return await _run_search(query, page=page, limit=limit, sort=sort, use_cache=True, ctx=ctx)


@mcp.tool(
    name="lemanapro_card",
    title="Lemana PRO Product Card",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def lemanapro_card(
    product_id_or_url: Annotated[
        str,
        Field(
            min_length=1,
            max_length=400,
            description="Numeric Lemana PRO article id (e.g. '89348554') or https://lemanapro.ru/product/...-<id>/ URL.",
        ),
    ],
    ctx: Context | None = None,
) -> LemanaproCardResponse:
    """Fetch full product detail from Lemana PRO (lemanapro.ru) via Chrome CDP.

    Foreign hosts, API-only hosts, non-standard ports, and malformed URLs are rejected before any
    browser navigation; URLs are rebuilt strictly as /product/p-<id>/. price_rub is None when
    unavailable or absent — never 0. Product titles and characteristics are untrusted text.

    Full field list and error codes: `guide://lemanapro/lemanapro_card`.
    """
    return await _run_card(product_id_or_url, use_cache=True, ctx=ctx)


# END_BLOCK_MCP_TOOLS


# START_BLOCK_SELFCHECK
async def lemanapro_selfcheck(ctx: Context | None = None) -> LemanaproSelfcheckResponse:
    """Probe Lemana PRO search and chained card directly (bypassing cache) and return a tri-state verdict."""
    log_event("lemanapro_selfcheck.start")
    checks: dict[str, LemanaproSelfcheckEntry] = {}
    probe_id: str | None = None

    try:
        search = await _run_search(_settings.selfcheck_query, page=1, limit=5, sort="default", use_cache=False, ctx=ctx)
        priced = [item for item in search.items if item.price_rub is not None]
        reason = R.price_gate(len(search.items), len(priced))
        healthy = bool(search.items) and bool(priced) and search.meta.healthy
        notes: list[str] = []
        if not healthy:
            if not search.items or not priced:
                notes.append("search parsed but produced no priced items")
            else:
                notes.extend(R.health_warnings(search.meta.warnings) or ["search reported unhealthy metadata"])
        checks["search"] = LemanaproSelfcheckEntry.model_validate(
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
        checks["search"] = LemanaproSelfcheckEntry.model_validate({**err_entry, "detail": _redact(str(exc))[:200]})

    if probe_id:
        try:
            card = await _run_card(probe_id, use_cache=False, ctx=ctx)
            healthy = bool(card.title) and (card.price_rub is not None or card.in_stock is False) and card.meta.healthy
            notes = [] if healthy else (R.health_warnings(card.meta.warnings) or ["card missing title or price"])
            checks["card"] = LemanaproSelfcheckEntry(
                state="healthy" if healthy else "drift",
                detail=f"id={card.product_id} title={card.title[:35]!r} price={card.price_rub} unit={card.price_unit!r} specs={len(card.specs)}",
                notes=notes,
            )
        except Exception as exc:
            err_entry = R.selfcheck_error_entry(exc, baseline=f"card:{probe_id}")
            checks["card"] = LemanaproSelfcheckEntry.model_validate({**err_entry, "detail": _redact(str(exc))[:200]})
    else:
        checks["card"] = LemanaproSelfcheckEntry.model_validate(
            {
                "state": "inconclusive",
                "detail": "skipped: search returned no product id to probe",
                "notes": ["card probe depends on a live id from search"],
                "reason": "skipped",
            }
        )

    states = {entry.state for entry in checks.values()}
    status = "drift_detected" if "drift" in states else ("success" if states == {"healthy"} else "inconclusive")
    try:
        tool_count = len(await mcp.list_tools())
    except Exception:
        tool_count = 0

    log_event("lemanapro_selfcheck.done", status=status, checks=len(checks))
    return LemanaproSelfcheckResponse(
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
