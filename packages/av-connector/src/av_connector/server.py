"""Azbuka Vkusa (av.ru) MCP connector.

Azbuka Vkusa sits behind ServicePipe's JavaScript challenge loader on ``/``
(~1.8 KB HTML with ``servicepipe.tech`` + ``#id_spinner`` + ``/exhkqyad``) and
returns HTTP 450 (``Кажется, вы используете VPN``) on ``/robots.txt`` to plain
anonymous HTTP clients. Every read runs inside the operator's Chrome over CDP:
  * Search fetches same-origin ``/search?freeText=<query>`` and decodes the
    embedded Nuxt 3 ``#__NUXT_DATA__`` catalog payload in pure Python.
  * Product cards fetch same-origin SAP Commerce OCC JSON at
    ``/occ/api/products/<code>`` (HTTP 404 ``UnknownIdentifierException`` on
    missing codes).

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC.
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose read-only Azbuka Vkusa grocery search, product cards and CLI-only tri-state selfcheck over CDP.
# SCOPE: Paced in-browser same-origin fetch, host cooldown propagation, validated TTL cache admission and FastMCP wiring.
# DEPENDS: FastMCP; mcp_core CDP/cache/errors/http/kit/logging/output_schema/pacing/redact/resilience/resources; parser; models_output; settings; shape_reference.
# LINKS: M-AV; M-AV-PARSER; M-KIT; M-PACING; M-COMPARE; M-MARKETPLACE; R-AV-CONNECTOR; R-NO-FABRICATION; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; R-NAV-HOSTS.invariant.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _polite_wait: Enforce this connector's live pacing floor via mcp_core.kit.polite_wait.
# _extract_product_id: Strictly validate bare numeric codes or PAGE_HOSTS /i/<code> URLs.
# _check_cooldown: Fast-fail when av.ru or source 'av' is under an active host cooldown.
# _record_429_cooldown: Record Retry-After (or 30.0s default) in host_cooldowns and pacer.
# _cdp_fetch: Open av.ru in Chrome CDP under lock and issue a UTF-8 byte-capped in-page fetch().
# av_search: Search Azbuka Vkusa catalog via SSR #__NUXT_DATA__, caching only validated healthy results.
# av_card: Read one Azbuka Vkusa product card via /occ/api/products/<code> with strict SKU check.
# av_selfcheck: Uncached tri-state CLI canary chaining live search -> card; not an MCP tool.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import datetime
import json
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
from mcp_core.kit import polite_wait
from mcp_core.logging import log_event
from mcp_core.output_schema import apply_compact_output_schemas
from mcp_core.pacing import Pacer, host_cooldowns
from mcp_core.redact import redact_error_text as _redact
from mcp_core.resources import register_reference_resources
from mcp_core.transport.chrome_cdp import NavBlocked, open_page
from pydantic import Field

from av_connector import parser
from av_connector.models_output import (
    AvCardResponse,
    AvSearchResponse,
    AvSelfcheckResponse,
    MetaOut,
)
from av_connector.settings import get_settings
from av_connector.shape_reference import CARD_REQUIRED_KEYS, SEARCH_REQUIRED_KEYS

# START_BLOCK_RUNTIME_STATE
_settings = get_settings()

SERVER_VERSION = "2.12.0"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

PAGE_HOSTS = parser.PAGE_HOSTS
ALLOWED_HOSTS = parser.ALLOWED_HOSTS
SITE_BASE = parser.SITE_BASE
HOME_URL = parser.HOME_URL
DEFAULT_429_COOLDOWN_S = 30.0

MAX_BODY_BYTES = _settings.max_body_bytes
_min_gap = _settings.min_gap
_SELFCHECK_QUERY = "молоко"

SortOption = Literal["popular", "price_asc", "price_desc", "new"]

mcp = FastMCP(
    name="av-connector",
    version=SERVER_VERSION,
    instructions=(
        "Azbuka Vkusa (av.ru) grocery catalog: search and product cards in the operator's "
        "Chrome over CDP (ServicePipe blocks anonymous HTTP). Start with av_search; av_card "
        "takes a numeric product code (preserving leading zeros, e.g. '022975' or '232715') "
        "or an av.ru /i/<code>/ URL. Everyday price_rub is None when out of stock, hidden or "
        "loyalty-only — never 0; weighted items carry per-kg unit_price_rub separately. "
        "Full field lists and error codes live in `guide://<source>/<tool>` and `marketplace://errors`."
    ),
)

_cache: TTLCache[Any] = TTLCache(ttl_s=_settings.cache_ttl, max_entries=128)
_pacer = Pacer(_min_gap)
_cdp_lock = asyncio.Lock()

# In-page same-origin fetch with strict UTF-8 byte cap via TextEncoder (JSON string output).
_JS_FETCH = """async (args) => {
    try {
        const res = await fetch(args.url, {
            method: 'GET',
            credentials: 'include',
            headers: args.headers || {},
            signal: AbortSignal.timeout(args.timeoutMs || 25000),
        });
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
    """Space Azbuka Vkusa browser requests via ``_min_gap`` (kept as a module seam)."""
    await polite_wait(_pacer, _min_gap)


def _extract_product_id(raw: str) -> str | None:
    """Validate a bare numeric av.ru code or host-checked av.ru /i/<code>/ URL."""
    return parser.extract_product_id(raw)


def _check_cooldown() -> None:
    entry = host_cooldowns().active_for_hosts(ALLOWED_HOSTS, source="av")
    if entry is not None:
        raise_tool_error(RateLimitedError("av", retry_after_s=entry.remaining_s))


def _record_429_cooldown(raw_retry_after: Any = None) -> float:
    parsed = parse_retry_after(raw_retry_after if isinstance(raw_retry_after, str) else None)
    delay = parsed if (parsed is not None and parsed > 0) else DEFAULT_429_COOLDOWN_S
    _pacer.record_refusal()
    host_cooldowns().record("av.ru", delay, reason="rate_limited", status_code=429)
    host_cooldowns().record_source("av", delay, reason="rate_limited", status_code=429)
    return delay


def _record_success() -> None:
    _pacer.record_success()
    host_cooldowns().clear("av.ru")
    host_cooldowns().clear_source("av")


def _raise_nav_blocked(exc: NavBlocked) -> None:
    if exc.status == 429:
        delay = _record_429_cooldown()
        raise_tool_error(RateLimitedError("av", retry_after_s=delay))
    _pacer.record_refusal()
    if exc.status in (401, 403, 450):
        raise_tool_error(
            ChallengeRequiredError(
                f"Azbuka Vkusa refused navigation (HTTP {exc.status}). Open https://av.ru/ in the "
                "scraping-profile Chrome, pass any ServicePipe check, then retry.",
                provider="av",
                challenge_type="servicepipe",
            )
        )
    raise_tool_error(
        TransportDownError(
            f"Azbuka Vkusa navigation blocked (HTTP {exc.status}). Open https://av.ru/ in the "
            "scraping-profile Chrome, then retry."
        )
    )


async def _cdp_fetch(path: str, *, accept: str, ctx: Context | None) -> dict[str, Any]:
    """Open ``https://av.ru/`` over CDP and fetch a validated same-origin ``path``."""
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
                            "headers": {"Accept": accept},
                            "maxBytes": MAX_BODY_BYTES,
                            "timeoutMs": int(_settings.timeout * 1000),
                        },
                    ),
                    timeout=_settings.timeout + 5.0,
                )
        except NavBlocked as exc:
            _raise_nav_blocked(exc)
        except TimeoutError:
            raise_tool_error(UpstreamTimeoutError(f"Azbuka Vkusa CDP fetch timed out after {_settings.timeout:g}s"))
    if not isinstance(raw, str):
        raise_tool_error(ParserDriftError("in-page av.ru fetch returned non-string response"))
    try:
        envelope = json.loads(raw)
    except json.JSONDecodeError:
        raise_tool_error(ParserDriftError("in-page av.ru fetch returned invalid JSON envelope"))
    if not isinstance(envelope, dict):
        raise_tool_error(ParserDriftError("in-page av.ru fetch returned non-object envelope"))
    return envelope


def _check_fetch_envelope(
    envelope: dict[str, Any],
    *,
    cache_key: str,
    allow_not_found: bool = False,
    not_found_msg: str = "Azbuka Vkusa product not found.",
) -> str:
    """Validate HTTP status, byte cap, ServicePipe walls and 429 cooldowns; return body text."""
    raw_fetch_error = envelope.get("fetch_error")
    if isinstance(raw_fetch_error, str) and raw_fetch_error.strip():
        low_err = raw_fetch_error.lower()
        if "timeout" in low_err or "aborterror" in low_err or "aborted" in low_err:
            raise_tool_error(UpstreamTimeoutError(f"Azbuka Vkusa in-page fetch timed out: {_redact(raw_fetch_error)}"))
        raise_tool_error(TransportDownError(f"Azbuka Vkusa in-page fetch failed: {_redact(raw_fetch_error)}"))
    raw_status = envelope.get("status")
    if not isinstance(raw_status, int) or isinstance(raw_status, bool):
        raise_tool_error(ParserDriftError("av.ru in-page fetch envelope returned non-integer status"))
    status = raw_status
    text = str(envelope.get("text") or "")
    final_url = str(envelope.get("final_url") or "")

    if envelope.get("body_cap_exceeded") is True:
        raise_tool_error(TransportDownError(f"av.ru response exceeded {MAX_BODY_BYTES} byte cap"))
    if status == 429:
        _cache.invalidate(cache_key)
        delay = _record_429_cooldown(envelope.get("retry_after"))
        raise_tool_error(RateLimitedError("av", retry_after_s=delay))
    if parser.is_servicepipe_wall(text, final_url=final_url, status=status):
        _cache.invalidate(cache_key)
        _pacer.record_refusal()
        raise_tool_error(
            ChallengeRequiredError(
                "Azbuka Vkusa requires user action: open https://av.ru/ in the scraping-profile "
                "Chrome, pass the ServicePipe check, then retry.",
                provider="av",
                challenge_type="servicepipe",
            )
        )
    if allow_not_found and status == 404:
        _cache.invalidate(cache_key)
        raise_tool_error(NotFoundError(not_found_msg))
    if status == 403 or status == 401:
        _cache.invalidate(cache_key)
        _pacer.record_refusal()
        raise_tool_error(
            TransportDownError(
                f"Azbuka Vkusa refused the request (HTTP {status}). Open https://av.ru/ in the "
                "scraping-profile Chrome, pass any check, then retry."
            )
        )
    if status < 200 or status >= 300:
        raise_tool_error(TransportDownError(f"Azbuka Vkusa upstream returned HTTP {status}"))
    return text


# END_BLOCK_TRANSPORT_AND_GUARDS


# START_BLOCK_MCP_TOOLS
@mcp.tool(
    name="av_search",
    annotations=ToolAnnotations(
        title="Azbuka Vkusa Search",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def av_search(
    query: Annotated[str, Field(min_length=1, max_length=200, description="Search text, e.g. 'молоко 3.2%' or 'сыр'")],
    page: Annotated[int, Field(default=1, ge=1, le=50, description="1-based page number (up to 42 items/page).")] = 1,
    sort: Annotated[
        SortOption,
        Field(default="popular", description="Sort order: popular, price_asc, price_desc, or new."),
    ] = "popular",
    ctx: Context | None = None,
) -> AvSearchResponse:
    """Search Azbuka Vkusa (av.ru) groceries in the operator's Chrome over CDP.

    price_rub is the everyday public price for package_text and is None when out
    of stock, hidden, or loyalty-card-only — never 0. Weighted items expose the
    per-1-kg rate separately in unit_price_rub (unit_price_unit='кг'). An
    explicit zero-match search returns count=0 with info:no_results (healthy).

    Full field list and error codes: `guide://av/av_search`.
    """
    log_event("av_search.start", query=query[:60], page=page, sort=sort)
    try:
        cleaned = query.strip()
        if not cleaned:
            raise_tool_error(BadRequestError("query must contain non-whitespace characters"))
        path = parser.build_search_path(cleaned, page=page, sort=sort)
        cache_key = f"search:{path}"
        cached = _cache.get(cache_key)
        if cached is not None:
            block, tier = cached, "cache"
        else:
            envelope = await _cdp_fetch(path, accept="text/html,application/xhtml+xml,*/*;q=0.8", ctx=ctx)
            html = _check_fetch_envelope(envelope, cache_key=cache_key)
            try:
                block = parser.extract_search_block_from_html(html)
            except ValueError as exc:
                raise_tool_error(ParserDriftError(str(exc)))
            tier = "cdp"

        try:
            result, warnings = parser.parse_search_payload(block, query=cleaned, page=page, sort=sort, tier=tier)
        except ValueError as exc:
            _cache.invalidate(cache_key)
            raise_tool_error(ParserDriftError(str(exc)))

        if result.items:
            drift = R.shape_drift_warning(block, (k.split(".") for k in SEARCH_REQUIRED_KEYS), source="av_search")
            if drift:
                warnings = R.bound_warnings([*warnings, drift])

        attached = R.attach_meta(result.model_dump(by_alias=True, exclude={"meta"}), warnings, source="av_search")
        result.meta = MetaOut(**attached["_meta"])
        if tier == "cdp":
            _record_success()
            if result.meta.healthy:
                _cache.set(cache_key, block)
        return result
    except ToolError:
        raise
    except Exception as exc:
        log_event("av_search.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"av_search failed: {exc}"))


@mcp.tool(
    name="av_card",
    annotations=ToolAnnotations(
        title="Azbuka Vkusa Product Card",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def av_card(
    product_id_or_url: Annotated[
        str,
        Field(
            min_length=1,
            max_length=400,
            description=(
                "Azbuka Vkusa numeric product code (4..12 digits preserving leading zeros, e.g. '232715' or '022975') "
                "or full https://av.ru/i/<code>/ product URL"
            ),
        ),
    ],
    ctx: Context | None = None,
) -> AvCardResponse:
    """Fetch one Azbuka Vkusa (av.ru) product card via OCC JSON over CDP.

    price_rub is the everyday public price for package_text and is None when out
    of stock, hidden, or loyalty-card-only — never 0. Weighted items report the
    per-1-kg price separately in unit_price_rub. Buyer reviews/authors are never
    exposed.

    Full field list and error codes: `guide://av/av_card`.
    """
    log_event("av_card.start", input=product_id_or_url[:80])
    try:
        product_id = _extract_product_id(product_id_or_url)
        if product_id is None:
            raise_tool_error(
                BadRequestError(
                    f"could not extract an Azbuka Vkusa product code from {product_id_or_url!r}; "
                    "pass a 4..12-digit code (e.g. '232715' or '022975') or an https://av.ru/i/<code>/ URL"
                )
            )
        path = parser.build_card_api_path(product_id)
        cache_key = f"card:{product_id}"
        cached = _cache.get(cache_key)
        if cached is not None:
            data, tier = cached, "cache"
        else:
            envelope = await _cdp_fetch(path, accept="application/json, text/plain, */*", ctx=ctx)
            body = _check_fetch_envelope(
                envelope,
                cache_key=cache_key,
                allow_not_found=True,
                not_found_msg=f"Azbuka Vkusa product {product_id} was not found (HTTP 404).",
            )
            try:
                data = json.loads(body)
            except json.JSONDecodeError:
                raise_tool_error(ParserDriftError("av.ru OCC product endpoint returned non-JSON body"))
            if not isinstance(data, dict):
                raise_tool_error(ParserDriftError("av.ru OCC product endpoint returned non-object JSON"))
            tier = "cdp"

        try:
            result, warnings = parser.parse_card_payload(data, requested_id=product_id, tier=tier)
        except ValueError as exc:
            _cache.invalidate(cache_key)
            raise_tool_error(ParserDriftError(str(exc)))

        drift = R.shape_drift_warning(data, (k.split(".") for k in CARD_REQUIRED_KEYS), source="av_card")
        if drift:
            warnings = R.bound_warnings([*warnings, drift])

        attached = R.attach_meta(result.model_dump(by_alias=True, exclude={"meta"}), warnings, source="av_card")
        result.meta = MetaOut(**attached["_meta"])
        if tier == "cdp":
            _record_success()
            if result.meta.healthy:
                _cache.set(cache_key, data)
        return result
    except ToolError:
        raise
    except Exception as exc:
        log_event("av_card.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"av_card failed: {exc}"))


# END_BLOCK_MCP_TOOLS


# START_BLOCK_SELFCHECK
async def av_selfcheck(ctx: Context | None = None) -> AvSelfcheckResponse:
    """Uncached tri-state CLI drift canary for Azbuka Vkusa (av.ru); not an MCP tool."""
    log_event("av_selfcheck.start")
    try:
        result = await _av_selfcheck_impl(ctx)
        log_event("av_selfcheck.done", status=result.status)
        return result
    except ToolError:
        raise
    except Exception as exc:
        log_event("av_selfcheck.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"av_selfcheck failed: {exc}"))


async def _av_selfcheck_impl(ctx: Context | None) -> AvSelfcheckResponse:
    checks: dict[str, dict[str, Any]] = {}
    search_baseline = "cdp-av-search-v1"
    card_baseline = "cdp-av-card-v1"
    canary_id: str | None = None

    search_path = parser.build_search_path(_SELFCHECK_QUERY)
    try:
        async with asyncio.timeout(90):
            env = await _cdp_fetch(search_path, accept="text/html,application/xhtml+xml,*/*;q=0.8", ctx=ctx)
            html = _check_fetch_envelope(env, cache_key="__selfcheck_search__")
            block = parser.extract_search_block_from_html(html)
            search_res, warnings = parser.parse_search_payload(
                block, query=_SELFCHECK_QUERY, page=1, sort="popular", tier="cdp"
            )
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
            else:
                drift = R.shape_drift_warning(
                    block, (k.split(".") for k in SEARCH_REQUIRED_KEYS), source="av_selfcheck"
                )
                blocking = R.health_warnings(warnings)
                if drift:
                    checks["search"] = R.selfcheck_entry(
                        "drift",
                        baseline=search_baseline,
                        reason="shape_drift",
                        priced=len(priced),
                        notes=[drift],
                    )
                elif blocking:
                    checks["search"] = R.selfcheck_entry(
                        "drift",
                        baseline=search_baseline,
                        reason="parse_smoke_failed",
                        priced=len(priced),
                        notes=blocking[:4],
                    )
                else:
                    _record_success()
                    canary_id = priced[0].product_id
                    checks["search"] = R.selfcheck_entry(
                        "healthy",
                        baseline=search_baseline,
                        priced=len(priced),
                        notes=[f"{len(search_res.items)} items parsed, {len(priced)} priced"],
                    )

    if canary_id is None:
        checks["card"] = R.selfcheck_entry(
            "inconclusive",
            baseline=card_baseline,
            reason="baseline_gone",
            notes=["skipped card probe because search did not supply a live product_id"],
        )
    else:
        try:
            async with asyncio.timeout(90):
                env = await _cdp_fetch(
                    parser.build_card_api_path(canary_id),
                    accept="application/json, text/plain, */*",
                    ctx=ctx,
                )
                body = _check_fetch_envelope(env, cache_key="__selfcheck_card__", allow_not_found=True)
                data = json.loads(body)
                if not isinstance(data, dict):
                    raise ParserDriftError("av.ru card payload is not a JSON object")
                card_res, card_warnings = parser.parse_card_payload(data, requested_id=canary_id, tier="cdp")
        except TimeoutError:
            checks["card"] = R.selfcheck_entry(
                "inconclusive", baseline=card_baseline, reason="timeout", notes=["card fetch exceeded 90s"]
            )
        except Exception as exc:
            checks["card"] = R.selfcheck_error_entry(exc, baseline=card_baseline)
        else:
            card_drift = R.shape_drift_warning(data, (k.split(".") for k in CARD_REQUIRED_KEYS), source="av_selfcheck")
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
                    notes=[f"card {canary_id} returned no readable everyday price"],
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
                    notes=[f"card {canary_id} priced at {card_res.price_rub} RUB"],
                )

    result_dict = R.selfcheck_result(
        "av",
        checks,
        required=("search", "card"),
        server_version=SERVER_VERSION,
        server_started_at=SERVER_STARTED_AT,
        process_id=None,
    )
    return AvSelfcheckResponse(**result_dict)


# END_BLOCK_SELFCHECK

apply_compact_output_schemas(mcp)
register_reference_resources(mcp)
