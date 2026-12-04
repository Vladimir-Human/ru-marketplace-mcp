"""VseInstrumenti.ru MCP connector.

VseInstrumenti.ru sits behind ServicePipe's JavaScript challenge loader
(``x-sp-crid``, HTTP 403 ~1.9 KB with ``/exhkqyad`` noscript refresh; HTTP 307
on ``robots.txt``). Every read runs in the operator's own Chrome over CDP,
parses the rendered DOM and schema.org JSON-LD using shared helpers
(``mcp_core.dom.JS_HELPERS``), and raises ``ChallengeRequiredError`` whenever
ServicePipe asks for human verification.

Verified live 2026-12-04 on the owner's machine (warm Chrome CDP):
  * ``/search/?what=<utf8>`` renders ``[data-qa="products-tile"][data-any-offer-id]``
    either on ``/search/`` or via same-host redirect to ``/category/.../``.
  * ``/product/x-<offer_id>/`` redirects cleanly to canonical
    ``/product/<slug>-<offer_id>/`` with full ``schema.org/Product`` JSON-LD.
  * Out-of-stock tiles still render historical «Последняя цена»; prices are
    cleared to ``None`` whenever ``is_available is False``.
  * Recently-viewed / personal recommendation carousels on empty-search and
    404 pages are excluded from extraction.

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC.
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose read-only VseInstrumenti.ru search, product cards and CLI-only tri-state selfcheck over CDP.
# SCOPE: Paced CDP browser rendering, host cooldown propagation, validated TTL cache admission, ServicePipe wall detection and FastMCP wiring.
# DEPENDS: FastMCP; mcp_core CDP/cache/errors/http/kit/logging/output_schema/pacing/redact/resilience/resources; extract; models_output; settings; shape_reference.
# LINKS: M-VSEINSTRUMENTI; M-VSEINSTRUMENTI-EXTRACT; M-KIT; M-DOM; M-COMPARE; M-MARKETPLACE; R-VSEINSTRUMENTI-CONNECTOR; R-NO-FABRICATION; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; R-NAV-HOSTS.invariant.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _polite_wait: Enforce this connector's live pacing floor via mcp_core.kit.polite_wait.
# _check_cooldown: Fast-fail before CDP navigation when a shared 429 host cooldown is active.
# _mark_cdp_ok: Reset consecutive refusal counter and clear host cooldown after a clean render.
# _extract_product_id: Strictly validate bare offer IDs or PAGE_HOSTS product URLs.
# _search_item_from_tile: Map one extracted search tile onto VseinstrumentiSearchItemOut.
# _is_servicepipe_wall / _reject_servicepipe_wall: Detect and reject ServicePipe walls uncached.
# _cdp_render: Delegate paced browser navigation and JSON-string extraction to mcp_core.kit.render_json.
# _raise_nav_blocked: Map HTTP 404/429/block statuses onto typed ToolErrors and host cooldowns.
# _validate_search_items: Validate search items while keeping all-OOS pages healthy with info: notes.
# vseinstrumenti_search: Render search results, distinguish empty from drift, cache only healthy payloads.
# vseinstrumenti_card: Validate offer ID/URL, render canonical /product/x-<id>/ card, enforce ID match, cache only healthy cards.
# vseinstrumenti_selfcheck: Uncached tri-state CLI canary chaining search -> card and gating on R.price_gate; not an MCP tool.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import datetime
import os
from contextvars import ContextVar
from typing import Annotated, Any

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
    raise_tool_error,
    raise_tool_error_from,
)
from mcp_core.http import parse_retry_after
from mcp_core.kit import polite_wait, render_json
from mcp_core.logging import log_event
from mcp_core.output_schema import apply_compact_output_schemas
from mcp_core.pacing import Pacer, host_cooldowns
from mcp_core.redact import redact_error_text as _redact
from mcp_core.resources import register_reference_resources
from mcp_core.transport.chrome_cdp import NavBlocked
from pydantic import Field

from vseinstrumenti_connector import extract
from vseinstrumenti_connector.models_output import (
    MetaOut,
    VseinstrumentiCardResponse,
    VseinstrumentiSearchItemOut,
    VseinstrumentiSearchResponse,
    VseinstrumentiSelfcheckResponse,
)
from vseinstrumenti_connector.settings import get_settings
from vseinstrumenti_connector.shape_reference import SEARCH_REQUIRED_KEYS, SEARCH_SHAPE_REFERENCE

# START_BLOCK_RUNTIME_STATE
_settings = get_settings()

SERVER_VERSION = "2.12.0"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

PAGE_HOSTS = extract.PAGE_HOSTS
ALLOWED_HOSTS = extract.ALLOWED_HOSTS
SITE_BASE = extract.SITE_BASE
SEARCH_URL = extract.SEARCH_URL
HOME_URL = extract.HOME_URL
_COOLDOWN_HOST = "www.vseinstrumenti.ru"
_DEFAULT_429_COOLDOWN_S = 30.0

MAX_BODY_BYTES = _settings.max_body_bytes
_min_gap = _settings.min_gap

_SEARCH_EXTRACT_JS = extract.SEARCH_EXTRACT_JS
_CARD_EXTRACT_JS = extract.CARD_EXTRACT_JS
_SELFCHECK_QUERY = _settings.selfcheck_query

mcp = FastMCP(
    name="vseinstrumenti-connector",
    version=SERVER_VERSION,
    instructions=(
        "VseInstrumenti.ru DIY, tools and hardware catalog: search and product cards. "
        "Every read runs in the operator's own Chrome over CDP — ServicePipe blocks "
        "anonymous HTTP access. Start with vseinstrumenti_search; vseinstrumenti_card takes "
        "a numeric URL offer ID (e.g. '1712' or '964589') or a www.vseinstrumenti.ru "
        "/product/<slug>-<id>/ URL. "
        "Every tool's full field list and error codes are MCP resources "
        "(`guide://<source>/<tool>`); all error codes together are `marketplace://errors`."
    ),
)

_cache: TTLCache = TTLCache(ttl_s=_settings.cache_ttl, max_entries=128)
_pacer = Pacer(_min_gap)
_cdp_lock = asyncio.Lock()
_BYPASS_CACHE: ContextVar[bool] = ContextVar("_vseinstrumenti_bypass_cache", default=False)
# END_BLOCK_RUNTIME_STATE


# START_BLOCK_TRANSPORT_AND_GUARDS
async def _polite_wait() -> None:
    """Space VseInstrumenti navigations out via ``_min_gap`` (kept as a module seam)."""
    await polite_wait(_pacer, _min_gap)


def _check_cooldown() -> None:
    """Fast-fail before CDP navigation when a shared 429 host cooldown is active."""
    entry = host_cooldowns().active(_COOLDOWN_HOST)
    if entry is not None and entry.remaining_s > 0.0:
        raise_tool_error(RateLimitedError("vseinstrumenti", retry_after_s=round(entry.remaining_s, 1)))


def _mark_cdp_ok() -> None:
    """Recover pacer state and clear host cooldown after a clean non-wall render."""
    _pacer.record_success()
    host_cooldowns().clear(_COOLDOWN_HOST)


def _extract_product_id(raw: str) -> str | None:
    """Validate a bare numeric offer ID or host/port-checked vseinstrumenti.ru product URL."""
    return extract.extract_product_id(raw)


def _search_item_from_tile(tile: dict[str, Any]) -> VseinstrumentiSearchItemOut:
    """Map one extracted search tile onto the public wire shape."""
    return extract.search_item_from_tile(tile)


def _is_servicepipe_wall(data: dict[str, Any]) -> bool:
    """Detect positive ServicePipe challenge, /exhkqyad or /xpvnsulc/ wall markers."""
    return extract.is_servicepipe_wall(data)


def _reject_servicepipe_wall(payload: dict[str, Any], url: str) -> None:
    """Guard fresh and cached payloads before any catalog mapping."""
    if _is_servicepipe_wall(payload):
        _cache.invalidate(url)
        _pacer.record_refusal()
        raise_tool_error(
            ChallengeRequiredError(
                "VseInstrumenti requires user action: open https://www.vseinstrumenti.ru/ in the "
                "scraping-profile Chrome, pass the ServicePipe check, then retry.",
                provider="vseinstrumenti",
                challenge_type="servicepipe",
            )
        )


async def _cdp_render(url: str, extract_js: str, wait_ms: int, ctx: Context | None) -> dict[str, Any]:
    """Open ``url`` in the operator's Chrome over CDP and run ``extract_js``."""
    _ = ctx
    return await render_json(
        url,
        extract_js,
        wait_ms,
        lock=_cdp_lock,
        allowed_hosts=ALLOWED_HOSTS,
        wait=_polite_wait,
        max_body_bytes=MAX_BODY_BYTES,
        evaluate_timeout=_settings.timeout,
        wait_for_dom_parsed=True,
    )


def _raise_nav_blocked(exc: NavBlocked, *, allow_not_found: bool = False) -> None:
    """Map main-document HTTP block/refusal statuses onto typed ToolErrors and cooldowns."""
    if allow_not_found and exc.status == 404:
        raise_tool_error(NotFoundError("VseInstrumenti product card not found (HTTP 404)."))
    if exc.status == 429:
        _pacer.record_refusal()
        raw_ra = getattr(exc, "retry_after", None)
        parsed = parse_retry_after(raw_ra if isinstance(raw_ra, str) else None)
        delay = parsed if (parsed is not None and parsed > 0.0) else _DEFAULT_429_COOLDOWN_S
        host_cooldowns().record(_COOLDOWN_HOST, delay, reason="rate_limited", status_code=429)
        raise_tool_error(RateLimitedError("vseinstrumenti", retry_after_s=delay))
    _pacer.record_refusal()
    raise_tool_error(
        TransportDownError(
            f"VseInstrumenti navigation blocked (HTTP {exc.status}). Open https://www.vseinstrumenti.ru/ "
            "in the scraping-profile Chrome, pass any ServicePipe check, then retry."
        )
    )


def _validation_row(row: dict[str, Any]) -> dict[str, Any]:
    """Project is_available -> in_stock on a temporary dict for resilience validators."""
    copy_row = dict(row)
    copy_row["in_stock"] = row.get("is_available")
    return copy_row


def _validate_search_items(items: list[VseinstrumentiSearchItemOut], payload: dict[str, Any]) -> list[str]:
    """Validate search items, keeping all-OOS pages healthy with info: notes."""
    all_dicts = [it.model_dump() for it in items]
    in_stock_dicts = [d for d in all_dicts if d.get("is_available") is not False]
    warnings: list[str] = R.validate_items(
        [_validation_row(d) for d in all_dicts],
        require_title=True,
        absent_price=None,
    )
    if all_dicts and not in_stock_dicts:
        warnings.append("info:all_out_of_stock: all returned VseInstrumenti items are currently out of stock")
    elif in_stock_dicts:
        if not any(d.get("price_rub") is not None for d in in_stock_dicts):
            warnings.append("no_prices_on_page: none of the in-stock items carried a readable everyday price")
        oos_count = len(all_dicts) - len(in_stock_dicts)
        if oos_count:
            warnings.append(
                f"info:oos_items: {oos_count}/{len(all_dicts)} returned items are out of stock (prices cleared to None)"
            )
    drift = R.shape_drift_warning(payload, ((key,) for key in SEARCH_REQUIRED_KEYS), source="vseinstrumenti_search")
    if drift:
        warnings.append(drift)
    return R.bound_warnings(warnings)


# END_BLOCK_TRANSPORT_AND_GUARDS


# START_BLOCK_MCP_TOOLS
@mcp.tool(
    name="vseinstrumenti_search",
    annotations=ToolAnnotations(
        title="VseInstrumenti Search",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def vseinstrumenti_search(
    query: Annotated[
        str,
        Field(
            min_length=1,
            max_length=200,
            description="DIY/tools search text, e.g. 'перфоратор bosch' or 'Makita DF333DWAE'",
        ),
    ],
    ctx: Context | None = None,
) -> VseinstrumentiSearchResponse:
    """Search VseInstrumenti.ru DIY & hardware catalog in the operator's Chrome over CDP.

    price_rub is the regular everyday price and is None when absent or out of
    stock — never 0. Historical 'Последняя цена' values on out-of-stock tiles
    are cleared to None; recently-viewed carousels on empty search pages are
    excluded. An explicit zero-match page returns count=0 with an info:no_results
    note rather than parser_drift.

    Full field list and error codes: `guide://vseinstrumenti/vseinstrumenti_search`.
    """
    log_event("vseinstrumenti_search.start", query=query[:60])
    try:
        cleaned = query.strip()
        if not cleaned:
            raise_tool_error(BadRequestError("query must contain non-whitespace characters"))
        url = extract.build_search_url(cleaned)
        bypass = _BYPASS_CACHE.get()
        cached = None if bypass else _cache.get(url)
        if cached is not None:
            payload, tier = cached, "cache"
        else:
            _check_cooldown()
            try:
                payload = await _cdp_render(url, _SEARCH_EXTRACT_JS, wait_ms=7000, ctx=ctx)
            except NavBlocked as exc:
                _raise_nav_blocked(exc)
            tier = "cdp"

        _reject_servicepipe_wall(payload, url)
        if tier == "cdp":
            _mark_cdp_ok()

        items_raw = payload.get("items") if isinstance(payload.get("items"), list) else []
        if not items_raw and payload.get("empty_notice") is True:
            result = VseinstrumentiSearchResponse(query=cleaned, tier_used=tier, count=0, items=[])
            attached = R.attach_meta(
                result.model_dump(by_alias=True, exclude={"meta"}),
                R.bound_warnings(["info:no_results: VseInstrumenti reported zero matches for this query"]),
                source="vseinstrumenti_search",
            )
            result.meta = MetaOut(**attached["_meta"])
            if tier == "cdp" and not bypass and result.meta.healthy:
                _cache.set(url, payload)
            return result

        if not items_raw:
            raise_tool_error(
                ParserDriftError(
                    "rendered VseInstrumenti search page yielded zero product tiles without an empty-search notice — "
                    "the DOM shape may have moved; verify manually"
                )
            )

        items = [_search_item_from_tile(it) for it in items_raw if isinstance(it, dict)]
        warnings = _validate_search_items(items, payload)
        result = VseinstrumentiSearchResponse(query=cleaned, tier_used=tier, count=len(items), items=items)
        attached = R.attach_meta(
            result.model_dump(by_alias=True, exclude={"meta"}),
            warnings,
            source="vseinstrumenti_search",
        )
        result.meta = MetaOut(**attached["_meta"])
        if tier == "cdp" and not bypass and result.meta.healthy:
            _cache.set(url, payload)
        return result
    except ToolError:
        raise
    except Exception as exc:
        log_event("vseinstrumenti_search.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"vseinstrumenti_search failed: {exc}"))


@mcp.tool(
    name="vseinstrumenti_card",
    annotations=ToolAnnotations(
        title="VseInstrumenti Product Card",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def vseinstrumenti_card(
    product_id_or_url: Annotated[
        str,
        Field(
            min_length=1,
            max_length=400,
            description=(
                "VseInstrumenti numeric URL offer ID (3..12 digits, e.g. '1712' or '964589') or full "
                "www.vseinstrumenti.ru /product/<slug>-<id>/ URL"
            ),
        ),
    ],
    ctx: Context | None = None,
) -> VseinstrumentiCardResponse:
    """Fetch one VseInstrumenti.ru product card in the operator's Chrome over CDP.

    price_rub is the regular everyday price and is None when absent or out of
    stock — never 0. Savings badges, SberSpasibo bonuses, B2B promo discounts,
    installment buttons and courier delivery fees are excluded. Returned card
    product_id is strictly verified against the requested ID.

    Full field list and error codes: `guide://vseinstrumenti/vseinstrumenti_card`.
    """
    log_event("vseinstrumenti_card.start", input=product_id_or_url[:80])
    try:
        product_id = _extract_product_id(product_id_or_url)
        if product_id is None:
            raise_tool_error(
                BadRequestError(
                    f"could not extract a VseInstrumenti offer ID from {product_id_or_url!r}; "
                    "pass a numeric URL offer ID (3..12 digits, e.g. '1712') or a www.vseinstrumenti.ru "
                    "/product/<slug>-<digits>/ URL"
                )
            )
        url = extract.build_card_url(product_id)
        bypass = _BYPASS_CACHE.get()
        cached = None if bypass else _cache.get(url)
        if cached is not None:
            payload, tier = cached, "cache"
        else:
            _check_cooldown()
            try:
                payload = await _cdp_render(url, _CARD_EXTRACT_JS, wait_ms=7000, ctx=ctx)
            except NavBlocked as exc:
                _raise_nav_blocked(exc, allow_not_found=True)
            tier = "cdp"

        _reject_servicepipe_wall(payload, url)
        if tier == "cdp":
            _mark_cdp_ok()

        if extract.is_card_not_found(payload):
            _cache.invalidate(url)
            raise_tool_error(NotFoundError(f"VseInstrumenti product {product_id} was not found."))

        try:
            result, card_warnings = extract.card_from_payload(
                payload, requested_id=product_id, fallback_url=url, tier=tier
            )
        except ValueError as exc:
            _cache.invalidate(url)
            raise_tool_error(ParserDriftError(f"vseinstrumenti_card: {exc}", provider="vseinstrumenti"))

        if result.title is None and result.price_rub is None:
            raise_tool_error(
                ParserDriftError(
                    "rendered VseInstrumenti card has neither title nor price — the card shape moved; verify manually"
                )
            )

        card_dict = result.model_dump(by_alias=True, exclude={"meta"})
        warnings = R.bound_warnings([*R.validate_offer(_validation_row(card_dict), require_title=True), *card_warnings])
        attached = R.attach_meta(card_dict, warnings, source="vseinstrumenti_card")
        result.meta = MetaOut(**attached["_meta"])
        if tier == "cdp" and not bypass and result.meta.healthy:
            _cache.set(url, payload)
        return result
    except ToolError:
        raise
    except Exception as exc:
        log_event("vseinstrumenti_card.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"vseinstrumenti_card failed: {exc}"))


# END_BLOCK_MCP_TOOLS


# START_BLOCK_SELFCHECK
def _evaluate_search_check(payload: dict[str, Any], baseline: str) -> tuple[dict[str, Any], str | None]:
    """Evaluate one uncached search render for vseinstrumenti_selfcheck and return (entry, probe_id)."""
    items_raw = payload.get("items") if isinstance(payload.get("items"), list) else []
    if _is_servicepipe_wall(payload):
        return (
            R.selfcheck_entry(
                "inconclusive",
                baseline=baseline,
                reason="blocked",
                notes=["ServicePipe challenge or /exhkqyad check in rendered page"],
            ),
            None,
        )
    if not items_raw:
        if payload.get("empty_notice") is True:
            return (
                R.selfcheck_entry(
                    "inconclusive",
                    baseline=baseline,
                    reason="baseline_gone",
                    notes=[f"canary query {_SELFCHECK_QUERY!r} returned explicit empty-search notice"],
                ),
                None,
            )
        return R.selfcheck_entry("drift", baseline=baseline, reason="parse_smoke_failed", notes=["zero tiles"]), None

    live_signature = R.shape_signature(payload)
    drift = R.diff_keys(SEARCH_SHAPE_REFERENCE, live_signature)
    missing_required = [
        key for key in SEARCH_REQUIRED_KEYS if not any(entry.startswith(f"{key}:") for entry in live_signature)
    ]
    if missing_required:
        return (
            R.selfcheck_entry(
                "drift",
                baseline=baseline,
                reason="shape_drift",
                notes=[f"{len(items_raw)} tiles extracted", f"required paths missing: {', '.join(missing_required)}"],
                shape_missing=drift["missing"],
                shape_added=drift["added"],
            ),
            None,
        )

    items = [_search_item_from_tile(it) for it in items_raw if isinstance(it, dict)]
    priced = [it for it in items if it.price_rub is not None]
    if reason := R.price_gate(len(items), len(priced)):
        return (
            R.selfcheck_entry(
                "drift",
                baseline=baseline,
                reason=reason,
                priced=0,
                notes=["no tile carries a regular price the search tool can read"],
            ),
            None,
        )
    blocking = R.health_warnings(_validate_search_items(items, payload))
    if blocking:
        return (
            R.selfcheck_entry(
                "drift",
                baseline=baseline,
                reason="parse_smoke_failed",
                priced=len(priced),
                notes=blocking[:4],
            ),
            None,
        )
    probe_id = next((it.product_id for it in priced if it.product_id), None)
    notes = [f"{len(items_raw)} tiles extracted", "shape matches captured reference"]
    if drift["added"]:
        notes.append(f"{len(drift['added'])} new paths vs baseline (informational)")
    return (
        R.selfcheck_entry("healthy", baseline=baseline, notes=notes, shape_added=drift["added"], priced=len(priced)),
        probe_id,
    )


def _nav_blocked_selfcheck_entry(exc: NavBlocked, baseline: str) -> dict[str, Any]:
    if exc.status == 429:
        _pacer.record_refusal()
        raw_ra = getattr(exc, "retry_after", None)
        parsed = parse_retry_after(raw_ra if isinstance(raw_ra, str) else None)
        delay = parsed if (parsed is not None and parsed > 0.0) else _DEFAULT_429_COOLDOWN_S
        host_cooldowns().record(_COOLDOWN_HOST, delay, reason="rate_limited", status_code=429)
        reason = "rate_limited"
    elif exc.status in (401, 403, 407, 503):
        _pacer.record_refusal()
        reason = "blocked"
    elif exc.status == 404:
        reason = "baseline_gone"
    else:
        reason = "transport_down"
    return R.selfcheck_entry("inconclusive", baseline=baseline, reason=reason, notes=[f"HTTP {exc.status}"])


# CLI-only drift canary: ``marketplace-mcp doctor`` imports and calls
# vseinstrumenti_selfcheck() directly. Deliberately NOT registered as an MCP tool.
async def vseinstrumenti_selfcheck(ctx: Context | None = None) -> VseinstrumentiSelfcheckResponse:
    """Structural drift canary for VseInstrumenti.ru (tri-state, uncached, search -> card)."""
    log_event("vseinstrumenti_selfcheck.start")
    try:
        result = await _vseinstrumenti_selfcheck_impl(ctx)
        log_event("vseinstrumenti_selfcheck.done", status=result.status)
        return result
    except ToolError:
        raise
    except Exception as exc:
        log_event("vseinstrumenti_selfcheck.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"vseinstrumenti_selfcheck failed: {exc}"))


async def _vseinstrumenti_selfcheck_impl(ctx: Context | None) -> VseinstrumentiSelfcheckResponse:
    checks: dict[str, dict[str, Any]] = {}
    search_baseline = "cdp-search-shape-v1"
    probe_id: str | None = None

    token = _BYPASS_CACHE.set(True)
    try:
        url = extract.build_search_url(_SELFCHECK_QUERY)
        try:
            _check_cooldown()
            async with asyncio.timeout(90):
                payload = await _cdp_render(url, _SEARCH_EXTRACT_JS, wait_ms=7000, ctx=ctx)
        except TimeoutError:
            checks["search"] = R.selfcheck_entry(
                "inconclusive", baseline=search_baseline, reason="timeout", notes=["render exceeded 90s"]
            )
        except NavBlocked as exc:
            checks["search"] = _nav_blocked_selfcheck_entry(exc, search_baseline)
        except Exception as exc:
            checks["search"] = R.selfcheck_error_entry(exc, baseline=search_baseline)
        else:
            checks["search"], probe_id = _evaluate_search_check(payload, search_baseline)
            if checks["search"].get("state") == "healthy":
                _mark_cdp_ok()

        if probe_id:
            try:
                card = await vseinstrumenti_card(product_id_or_url=probe_id, ctx=ctx)
                if card.title and card.price_rub is not None and card.meta.healthy:
                    checks["card"] = R.selfcheck_entry(
                        "healthy",
                        baseline=f"cdp-card:{probe_id}",
                        priced=1,
                        notes=[f"card {probe_id} parsed with price {card.price_rub}"],
                    )
                else:
                    checks["card"] = R.selfcheck_entry(
                        "drift",
                        baseline=f"cdp-card:{probe_id}",
                        reason="no_prices" if card.price_rub is None else "parse_smoke_failed",
                        priced=1 if card.price_rub is not None else 0,
                        notes=list(card.meta.warnings) or ["card missing title or everyday price"],
                    )
            except Exception as exc:
                checks["card"] = R.selfcheck_error_entry(exc, baseline=f"cdp-card:{probe_id}")
        else:
            checks["card"] = R.selfcheck_entry(
                "inconclusive",
                baseline="cdp-card",
                reason="skipped",
                notes=["card probe depends on a priced live ID from search"],
            )
    finally:
        _BYPASS_CACHE.reset(token)

    result_dict = R.selfcheck_result(
        "vseinstrumenti",
        checks,
        required=("search", "card"),
        server_version=SERVER_VERSION,
        server_started_at=SERVER_STARTED_AT,
        process_id=os.getpid(),
    )
    return VseinstrumentiSelfcheckResponse(**result_dict)


# END_BLOCK_SELFCHECK

apply_compact_output_schemas(mcp)
register_reference_resources(mcp)
