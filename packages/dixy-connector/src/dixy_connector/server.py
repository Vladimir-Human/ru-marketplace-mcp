"""Dixy (dixy.ru) MCP connector.

Dixy sits behind QRATOR (``server: QRATOR``): plain anonymous requests to
``/ajax/listing-json.php`` without a browser session/referer return HTTP 403
``Forbidden (Transaction ID: ...)``. Every read here runs inside the operator's
Chrome over CDP:
  * Search issues a same-origin in-page ``fetch()`` to
    ``/ajax/listing-json.php?block=product-list&...&getFullData&gl_filter=&useTracking=true&collect_stat``
    with ``referrer: "https://dixy.ru/catalog/"`` and ``X-Requested-With: XMLHttpRequest``.
  * Product cards fetch same-origin ``/product/<slug>/`` and decode the
    embedded ``module.initElementData({...})`` JSON object plus LD+JSON.

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC.
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose read-only Dixy grocery search, product cards and CLI-only tri-state selfcheck over CDP.
# SCOPE: Paced in-browser same-origin fetch, host cooldown propagation, validated TTL cache admission and FastMCP wiring.
# DEPENDS: FastMCP; mcp_core CDP/cache/errors/http/kit/logging/output_schema/pacing/redact/resilience/resources; parser; models_output; settings; shape_reference.
# LINKS: M-DIXY; M-DIXY-PARSER; M-KIT; M-PACING; M-COMPARE; M-MARKETPLACE; R-DIXY-CONNECTOR; R-NO-FABRICATION; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; R-NAV-HOSTS.invariant.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _polite_wait: Enforce this connector's live pacing floor via mcp_core.kit.polite_wait.
# _extract_product_slug: Strictly validate bare Dixy slugs or PAGE_HOSTS /product/<slug>/ URLs.
# _check_cooldown: Fast-fail when dixy.ru or source 'dixy' is under an active host cooldown.
# _record_429_cooldown: Record Retry-After (or 30.0s default) in host_cooldowns and pacer.
# _cdp_fetch: Open dixy.ru in Chrome CDP under lock and issue a UTF-8 byte-capped in-page fetch().
# dixy_search: Search Dixy catalog via listing-json.php, suppressing empty-search fallbacks.
# dixy_card: Read one Dixy product card via /product/<slug>/ with strict slug verification.
# dixy_selfcheck: Uncached tri-state CLI canary chaining live search -> card; not an MCP tool.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import datetime
import json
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
    UpstreamTimeoutError,
    raise_tool_error,
    raise_tool_error_from,
)
from mcp_core.http import parse_retry_after
from mcp_core.kit import polite_wait
from mcp_core.logging import log_event
from mcp_core.output_schema import apply_compact_output_schemas
from mcp_core.pacing import Pacer, host_cooldowns
from mcp_core.redact import redact_error_text as _redact
from mcp_core.resources import register_reference_resources
from mcp_core.transport.chrome_cdp import NavBlocked, open_page
from pydantic import Field

from dixy_connector import parser
from dixy_connector.models_output import (
    DixyCardResponse,
    DixySearchResponse,
    DixySelfcheckResponse,
    MetaOut,
)
from dixy_connector.settings import get_settings
from dixy_connector.shape_reference import CARD_REQUIRED_KEYS, SEARCH_REQUIRED_KEYS

# START_BLOCK_RUNTIME_STATE
_settings = get_settings()

SERVER_VERSION = "2.12.0"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

PAGE_HOSTS = parser.PAGE_HOSTS
ALLOWED_HOSTS = parser.ALLOWED_HOSTS
SITE_BASE = parser.SITE_BASE
HOME_URL = parser.HOME_URL
CATALOG_REFERRER = parser.CATALOG_REFERRER
DEFAULT_429_COOLDOWN_S = 30.0

MAX_BODY_BYTES = _settings.max_body_bytes
_min_gap = _settings.min_gap
_SELFCHECK_QUERY = "молоко"

mcp = FastMCP(
    name="dixy-connector",
    version=SERVER_VERSION,
    instructions=(
        "Dixy (dixy.ru) grocery catalog: search and product cards in the operator's "
        "Chrome over CDP (Qrator). Start with dixy_search; dixy_card takes a canonical "
        "product slug (e.g. 'banany-spelye-10e0074360') or an https://dixy.ru/product/<slug>/ URL. "
        "Everyday price_rub is strictly separate from Klub Druzey Dixy (card_price_rub) and is "
        "None when out of stock, hidden, or card-only — never 0. "
        "Full field lists and error codes live in `guide://<source>/<tool>` and `marketplace://errors`."
    ),
)

_cache: TTLCache[Any] = TTLCache(ttl_s=_settings.cache_ttl, max_entries=128)
_pacer = Pacer(_min_gap)
_cdp_lock = asyncio.Lock()

# In-page same-origin fetch with strict UTF-8 byte cap via TextEncoder (JSON string output).
_JS_FETCH = """async (args) => {
    try {
        const opts = {
            method: 'GET',
            credentials: 'include',
            headers: args.headers || {},
            signal: AbortSignal.timeout(args.timeoutMs || 25000),
        };
        if (args.referrer) opts.referrer = args.referrer;
        const res = await fetch(args.url, opts);
        const text = await res.text();
        const byteLen = new TextEncoder().encode(text).length;
        if (byteLen > args.maxBytes) {
            return JSON.stringify({
                status: res.status,
                retry_after: res.headers.get('retry-after'),
                content_type: res.headers.get('content-type') || '',
                final_url: res.url || '',
                text: '',
                body_cap_exceeded: true,
            });
        }
        return JSON.stringify({
            status: res.status,
            retry_after: res.headers.get('retry-after'),
            content_type: res.headers.get('content-type') || '',
            final_url: res.url || '',
            text: text,
            body_cap_exceeded: false,
        });
    } catch (err) {
        const name = err && err.name ? String(err.name) : 'Error';
        const msg = err && err.message ? String(err.message) : String(err);
        return JSON.stringify({
            status: 0,
            fetch_error: `${name}: ${msg}`,
        });
    }
}"""
# END_BLOCK_RUNTIME_STATE


# START_BLOCK_TRANSPORT_AND_GUARDS
async def _polite_wait() -> None:
    """Space Dixy browser requests via ``_min_gap`` (kept as a module seam)."""
    await polite_wait(_pacer, _min_gap)


def _extract_product_slug(raw: str) -> str | None:
    """Validate a bare Dixy slug or host-checked dixy.ru /product/<slug>/ URL."""
    return parser.extract_product_slug(raw)


def _check_cooldown() -> None:
    entry = host_cooldowns().active_for_hosts(ALLOWED_HOSTS, source="dixy")
    if entry is not None:
        raise_tool_error(RateLimitedError("dixy", retry_after_s=entry.remaining_s))


def _record_429_cooldown(raw_retry_after: Any = None) -> float:
    parsed = parse_retry_after(raw_retry_after if isinstance(raw_retry_after, str) else None)
    delay = parsed if (parsed is not None and parsed > 0) else DEFAULT_429_COOLDOWN_S
    _pacer.record_refusal()
    host_cooldowns().record("dixy.ru", delay, reason="rate_limited", status_code=429)
    host_cooldowns().record_source("dixy", delay, reason="rate_limited", status_code=429)
    return delay


def _record_success() -> None:
    _pacer.record_success()
    host_cooldowns().clear("dixy.ru")
    host_cooldowns().clear_source("dixy")


def _raise_nav_blocked(exc: NavBlocked) -> None:
    if exc.status == 429:
        delay = _record_429_cooldown()
        raise_tool_error(RateLimitedError("dixy", retry_after_s=delay))
    _pacer.record_refusal()
    if exc.status in (401, 403):
        raise_tool_error(
            ChallengeRequiredError(
                f"Dixy refused navigation (HTTP {exc.status}). Open https://dixy.ru/ in the "
                "scraping-profile Chrome, pass any Qrator check, then retry.",
                provider="dixy",
                challenge_type="qrator",
            )
        )
    raise_tool_error(
        TransportDownError(
            f"Dixy navigation blocked (HTTP {exc.status}). Open https://dixy.ru/ in the "
            "scraping-profile Chrome, then retry."
        )
    )


async def _cdp_fetch(
    path: str,
    *,
    headers: dict[str, str],
    referrer: str | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Open ``https://dixy.ru/`` over CDP and fetch a validated same-origin ``path``."""
    _ = ctx
    _check_cooldown()
    if not path.startswith("/") or path.startswith("//"):
        raise_tool_error(BadRequestError("internal fetch path must be site-relative"))
    async with _cdp_lock:
        await _polite_wait()
        try:
            async with open_page(
                HOME_URL,
                wait_ms=_settings.wait_ms,
                allowed_hosts=PAGE_HOSTS,
                wait_for_dom_parsed=True,
            ) as page:
                raw = await asyncio.wait_for(
                    page.evaluate(
                        _JS_FETCH,
                        {
                            "url": path,
                            "headers": headers,
                            "referrer": referrer,
                            "maxBytes": MAX_BODY_BYTES,
                            "timeoutMs": int(_settings.timeout * 1000),
                        },
                    ),
                    timeout=_settings.timeout + 5.0,
                )
        except NavBlocked as exc:
            _raise_nav_blocked(exc)
        except TimeoutError:
            raise_tool_error(UpstreamTimeoutError(f"Dixy CDP fetch timed out after {_settings.timeout:g}s"))
    if not isinstance(raw, str):
        raise_tool_error(ParserDriftError("in-page dixy.ru fetch returned non-string response"))
    try:
        envelope = json.loads(raw)
    except json.JSONDecodeError:
        raise_tool_error(ParserDriftError("in-page dixy.ru fetch returned invalid JSON envelope"))
    if not isinstance(envelope, dict):
        raise_tool_error(ParserDriftError("in-page dixy.ru fetch returned non-object envelope"))
    return envelope


def _check_fetch_envelope(
    envelope: dict[str, Any],
    *,
    cache_key: str,
    allow_not_found: bool = False,
    not_found_msg: str = "Dixy product not found.",
) -> str:
    """Validate HTTP status, byte cap, Qrator walls and 429 cooldowns; return body text."""
    raw_fetch_error = envelope.get("fetch_error")
    if isinstance(raw_fetch_error, str) and raw_fetch_error.strip():
        low_err = raw_fetch_error.lower()
        if "timeout" in low_err or "aborterror" in low_err or "aborted" in low_err:
            raise_tool_error(UpstreamTimeoutError(f"Dixy in-page fetch timed out: {_redact(raw_fetch_error)}"))
        raise_tool_error(TransportDownError(f"Dixy in-page fetch failed: {_redact(raw_fetch_error)}"))
    raw_status = envelope.get("status")
    if not isinstance(raw_status, int) or isinstance(raw_status, bool):
        raise_tool_error(ParserDriftError("dixy.ru in-page fetch envelope returned non-integer status"))
    status = raw_status
    text = str(envelope.get("text") or "")
    final_url = str(envelope.get("final_url") or "")

    if envelope.get("body_cap_exceeded") is True:
        raise_tool_error(TransportDownError(f"dixy.ru response exceeded {MAX_BODY_BYTES} byte cap"))
    if status == 429:
        _cache.invalidate(cache_key)
        delay = _record_429_cooldown(envelope.get("retry_after"))
        raise_tool_error(RateLimitedError("dixy", retry_after_s=delay))
    if parser.is_qrator_wall(text, final_url=final_url, status=status):
        _cache.invalidate(cache_key)
        _pacer.record_refusal()
        raise_tool_error(
            ChallengeRequiredError(
                "Dixy requires user action: open https://dixy.ru/ in the scraping-profile "
                "Chrome, pass any Qrator check, then retry.",
                provider="dixy",
                challenge_type="qrator",
            )
        )
    if allow_not_found and status == 404:
        _cache.invalidate(cache_key)
        raise_tool_error(NotFoundError(not_found_msg))
    if status in (401, 403):
        _cache.invalidate(cache_key)
        _pacer.record_refusal()
        raise_tool_error(
            TransportDownError(
                f"Dixy refused the request (HTTP {status}). Open https://dixy.ru/ in the "
                "scraping-profile Chrome, pass any check, then retry."
            )
        )
    if status < 200 or status >= 300:
        raise_tool_error(TransportDownError(f"Dixy upstream returned HTTP {status}"))
    return text


# END_BLOCK_TRANSPORT_AND_GUARDS


# START_BLOCK_MCP_TOOLS
@mcp.tool(
    name="dixy_search",
    annotations=ToolAnnotations(
        title="Dixy Search",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def dixy_search(
    query: Annotated[str, Field(min_length=1, max_length=200, description="Search text, e.g. 'молоко' or 'бананы'")],
    page: Annotated[int, Field(default=1, ge=1, le=50, description="1-based page number.")] = 1,
    limit: Annotated[int, Field(default=30, ge=1, le=60, description="Items per page (default 30).")] = 30,
    ctx: Context | None = None,
) -> DixySearchResponse:
    """Search Dixy (dixy.ru) groceries in the operator's Chrome over CDP.

    price_rub is the everyday non-card price and is None when out of stock,
    hidden, or card-only — never 0. Klub Druzey Dixy (status='kdd') card prices
    stay strictly separate in card_price_rub. Zero-match fallback
    recommendations (search_info.empty=true) are suppressed into count=0 with
    info:no_results (healthy).

    Full field list and error codes: `guide://dixy/dixy_search`.
    """
    log_event("dixy_search.start", query=query[:60], page=page, limit=limit)
    try:
        cleaned = query.strip()
        if not cleaned:
            raise_tool_error(BadRequestError("query must contain non-whitespace characters"))
        path = parser.build_search_path(cleaned, page=page, limit=limit)
        cache_key = f"search:{path}"
        cached = _cache.get(cache_key)
        if cached is not None:
            raw_json, tier = cached, "cache"
        else:
            envelope = await _cdp_fetch(
                path,
                headers={
                    "X-Requested-With": "XMLHttpRequest",
                    "Accept": "application/json, text/javascript, */*; q=0.01",
                },
                referrer=CATALOG_REFERRER,
                ctx=ctx,
            )
            body = _check_fetch_envelope(envelope, cache_key=cache_key)
            try:
                raw_json = json.loads(body)
            except json.JSONDecodeError:
                raise_tool_error(ParserDriftError("dixy.ru listing-json endpoint returned non-JSON body"))
            tier = "cdp"

        try:
            result, warnings = parser.parse_search_payload(raw_json, query=cleaned, page=page, tier=tier)
        except ValueError as exc:
            _cache.invalidate(cache_key)
            raise_tool_error(ParserDriftError(str(exc)))

        if result.items:
            block = parser.unwrap_listing_block(raw_json)
            drift = R.shape_drift_warning(block, (k.split(".") for k in SEARCH_REQUIRED_KEYS), source="dixy_search")
            if drift:
                warnings = R.bound_warnings([*warnings, drift])

        attached = R.attach_meta(result.model_dump(by_alias=True, exclude={"meta"}), warnings, source="dixy_search")
        result.meta = MetaOut(**attached["_meta"])
        if tier == "cdp":
            _record_success()
            if result.meta.healthy:
                _cache.set(cache_key, raw_json)
        return result
    except ToolError:
        raise
    except Exception as exc:
        log_event("dixy_search.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"dixy_search failed: {exc}"))


@mcp.tool(
    name="dixy_card",
    annotations=ToolAnnotations(
        title="Dixy Product Card",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def dixy_card(
    product_slug_or_url: Annotated[
        str,
        Field(
            min_length=1,
            max_length=400,
            description=(
                "Dixy canonical product slug from dixy_search (e.g. 'banany-spelye-10e0074360') "
                "or full https://dixy.ru/product/<slug>/ URL"
            ),
        ),
    ],
    ctx: Context | None = None,
) -> DixyCardResponse:
    """Fetch one Dixy (dixy.ru) product card via SSR initElementData over CDP.

    price_rub is the everyday non-card price and is None when out of stock,
    hidden, or card-only — never 0. Klub Druzey Dixy card prices stay separate
    in card_price_rub. Weighted goods expose per-1-kg unit_price_rub and
    min_order_quantum.

    Full field list and error codes: `guide://dixy/dixy_card`.
    """
    log_event("dixy_card.start", input=product_slug_or_url[:80])
    try:
        slug = _extract_product_slug(product_slug_or_url)
        if slug is None:
            raise_tool_error(
                BadRequestError(
                    f"could not extract a Dixy product slug from {product_slug_or_url!r}; "
                    "pass a product slug from dixy_search (e.g. 'banany-spelye-10e0074360') "
                    "or an https://dixy.ru/product/<slug>/ URL"
                )
            )
        path = parser.build_card_path(slug)
        cache_key = f"card:{slug}"
        cached = _cache.get(cache_key)
        if cached is not None:
            html_body, tier = cached, "cache"
        else:
            envelope = await _cdp_fetch(
                path,
                headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
                ctx=ctx,
            )
            html_body = _check_fetch_envelope(
                envelope,
                cache_key=cache_key,
                allow_not_found=True,
                not_found_msg=f"Dixy product {slug!r} was not found (HTTP 404).",
            )
            tier = "cdp"

        try:
            result, warnings, raw_card = parser.parse_card_html(html_body, requested_slug=slug, tier=tier)
        except ValueError as exc:
            _cache.invalidate(cache_key)
            raise_tool_error(ParserDriftError(str(exc)))

        drift = R.shape_drift_warning(raw_card, (k.split(".") for k in CARD_REQUIRED_KEYS), source="dixy_card")
        if drift:
            warnings = R.bound_warnings([*warnings, drift])

        attached = R.attach_meta(result.model_dump(by_alias=True, exclude={"meta"}), warnings, source="dixy_card")
        result.meta = MetaOut(**attached["_meta"])
        if tier == "cdp":
            _record_success()
            if result.meta.healthy:
                _cache.set(cache_key, html_body)
        return result
    except ToolError:
        raise
    except Exception as exc:
        log_event("dixy_card.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"dixy_card failed: {exc}"))


# END_BLOCK_MCP_TOOLS


# START_BLOCK_SELFCHECK
async def dixy_selfcheck(ctx: Context | None = None) -> DixySelfcheckResponse:
    """Uncached tri-state CLI drift canary for Dixy (dixy.ru); not an MCP tool."""
    log_event("dixy_selfcheck.start")
    try:
        result = await _dixy_selfcheck_impl(ctx)
        log_event("dixy_selfcheck.done", status=result.status)
        return result
    except ToolError:
        raise
    except Exception as exc:
        log_event("dixy_selfcheck.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"dixy_selfcheck failed: {exc}"))


async def _dixy_selfcheck_impl(ctx: Context | None) -> DixySelfcheckResponse:
    checks: dict[str, dict[str, Any]] = {}
    search_baseline = "cdp-dixy-search-v1"
    card_baseline = "cdp-dixy-card-v1"
    canary_slug: str | None = None

    search_path = parser.build_search_path(_SELFCHECK_QUERY, page=1, limit=15)
    try:
        async with asyncio.timeout(90):
            env = await _cdp_fetch(
                search_path,
                headers={
                    "X-Requested-With": "XMLHttpRequest",
                    "Accept": "application/json, text/javascript, */*; q=0.01",
                },
                referrer=CATALOG_REFERRER,
                ctx=ctx,
            )
            body = _check_fetch_envelope(env, cache_key="__selfcheck_search__")
            raw_json = json.loads(body)
            search_res, warnings = parser.parse_search_payload(raw_json, query=_SELFCHECK_QUERY, page=1, tier="cdp")
    except TimeoutError:
        checks["search"] = R.selfcheck_entry(
            "inconclusive", baseline=search_baseline, reason="timeout", notes=["search exceeded 90s"]
        )
    except Exception as exc:
        checks["search"] = R.selfcheck_error_entry(exc, baseline=search_baseline)
    else:
        if not search_res.items:
            checks["search"] = R.selfcheck_entry(
                "inconclusive",
                baseline=search_baseline,
                reason="baseline_gone",
                notes=[f"canary query {_SELFCHECK_QUERY!r} returned zero items"],
            )
        else:
            priced = [it for it in search_res.items if it.price_rub is not None]
            if reason := R.price_gate(len(search_res.items), len(priced)):
                checks["search"] = R.selfcheck_entry(
                    "drift",
                    baseline=search_baseline,
                    reason=reason,
                    priced=0,
                    notes=["no search item carried a readable everyday price"],
                )
            elif shape_drift := R.shape_drift_warning(
                parser.unwrap_listing_block(raw_json),
                (k.split(".") for k in SEARCH_REQUIRED_KEYS),
                source="dixy_selfcheck",
            ):
                checks["search"] = R.selfcheck_entry(
                    "drift",
                    baseline=search_baseline,
                    reason="shape_drift",
                    priced=len(priced),
                    notes=[shape_drift],
                )
            elif blocking := R.health_warnings(warnings):
                checks["search"] = R.selfcheck_entry(
                    "drift",
                    baseline=search_baseline,
                    reason="parse_smoke_failed",
                    priced=len(priced),
                    notes=blocking[:4],
                )
            else:
                _record_success()
                canary_slug = next(
                    (it.product_id for it in priced if parser.extract_product_slug(it.product_id) is not None),
                    None,
                )
                checks["search"] = R.selfcheck_entry(
                    "healthy",
                    baseline=search_baseline,
                    priced=len(priced),
                    notes=[f"{len(search_res.items)} items parsed, {len(priced)} priced"],
                )

    if canary_slug is None:
        checks["card"] = R.selfcheck_entry(
            "inconclusive",
            baseline=card_baseline,
            reason="baseline_gone",
            notes=["skipped card probe because search did not supply a live product slug"],
        )
    else:
        try:
            async with asyncio.timeout(90):
                env = await _cdp_fetch(
                    parser.build_card_path(canary_slug),
                    headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
                    ctx=ctx,
                )
                html_body = _check_fetch_envelope(env, cache_key="__selfcheck_card__", allow_not_found=True)
                card_res, card_warnings, _raw = parser.parse_card_html(
                    html_body, requested_slug=canary_slug, tier="cdp"
                )
        except TimeoutError:
            checks["card"] = R.selfcheck_entry(
                "inconclusive", baseline=card_baseline, reason="timeout", notes=["card fetch exceeded 90s"]
            )
        except Exception as exc:
            checks["card"] = R.selfcheck_error_entry(exc, baseline=card_baseline)
        else:
            card_drift = R.shape_drift_warning(
                _raw, (k.split(".") for k in CARD_REQUIRED_KEYS), source="dixy_selfcheck"
            )
            if card_drift:
                checks["card"] = R.selfcheck_entry(
                    "drift",
                    baseline=card_baseline,
                    reason="shape_drift",
                    priced=1 if card_res.price_rub is not None else 0,
                    notes=[card_drift],
                )
            elif card_res.price_rub is None:
                checks["card"] = R.selfcheck_entry(
                    "drift",
                    baseline=card_baseline,
                    reason="no_prices",
                    priced=0,
                    notes=[f"card {canary_slug} returned no readable everyday price"],
                )
            elif blocking := R.health_warnings(card_warnings):
                checks["card"] = R.selfcheck_entry(
                    "drift",
                    baseline=card_baseline,
                    reason="parse_smoke_failed",
                    priced=1,
                    notes=blocking[:4],
                )
            else:
                _record_success()
                checks["card"] = R.selfcheck_entry(
                    "healthy",
                    baseline=card_baseline,
                    priced=1,
                    notes=[f"card {canary_slug} priced at {card_res.price_rub} RUB"],
                )

    result_dict = R.selfcheck_result(
        "dixy",
        checks,
        required=("search", "card"),
        server_version=SERVER_VERSION,
        server_started_at=SERVER_STARTED_AT,
        process_id=None,
    )
    return DixySelfcheckResponse(**result_dict)


# END_BLOCK_SELFCHECK

apply_compact_output_schemas(mcp)
register_reference_resources(mcp)
