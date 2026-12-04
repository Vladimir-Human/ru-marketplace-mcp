"""Perekrestok (www.perekrestok.ru) MCP connector.

Perekrestok gates ``www.perekrestok.ru`` behind ServicePipe's JavaScript
challenge loader and ``/xpvnsulc/`` verification: anonymous HTTPS requests
receive a ~1.8 KB ServicePipe loader shell (``x-sp-crid``). Inside the
operator's Chrome over CDP, the same-origin customer API answers structured
catalog JSON cleanly:

  * Search: ``POST /api/customer/1.4.1.0/catalog/product/feed``
  * Card:   ``GET  /api/customer/1.4.1.0/catalog/product/plu<plu>``

Verified live 2026-12-04 on the owner's machine (warm Chrome CDP):
  * Prices arrive in integer kopecks (``9999`` -> ``99.99`` RUB) and ratings
    on a ``0..500`` scale (``494`` -> ``4.94``).
  * Missing PLUs return HTTP 404 with ``NOT_FOUND_HTTP_EXCEPTION``.
  * The browser's ``session`` cookie ``accessToken`` is attached to the
    same-origin ``Auth`` header strictly inside browser JS and never leaves
    Chrome or enters Python logs/outputs.

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC.
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose read-only Perekrestok (perekrestok.ru) grocery search, product cards and CLI-only tri-state selfcheck over CDP.
# SCOPE: Single-tab same-origin CDP JSON fetches, validated TTL cache admission, ServicePipe detection and FastMCP wiring.
# DEPENDS: FastMCP; mcp_core CDP/cache/errors/http/kit/logging/output_schema/pacing/redact/resilience/resources; parser; models_output; settings; shape_reference.
# LINKS: M-PEREKRESTOK; M-PEREKRESTOK-PARSER; M-KIT; M-COMPARE; M-MARKETPLACE; R-PEREKRESTOK-CONNECTOR; R-NO-FABRICATION; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; R-NAV-HOSTS.invariant.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _polite_wait: Enforce this connector's live pacing floor via mcp_core.kit.polite_wait.
# _browser_session / _session_page: Lazily own one Chrome tab on www.perekrestok.ru under _cdp_lock.
# _cdp_fetch: Execute a same-origin body-capped fetch() inside Chrome with in-browser session Auth header.
# _decode_api_response: Enforce ServicePipe, 404, 429, 4xx/5xx and JSON shape checks on API responses.
# _validate_search_items: Validate parsed feed items, gating no_prices_on_page on in-stock rows.
# perekrestok_search: Paginated grocery search via /catalog/product/feed, caching only healthy responses.
# perekrestok_card: Validate PLU/URL, fetch /catalog/product/plu<plu>, cache only healthy cards.
# _probe_search / _probe_card / perekrestok_selfcheck: Uncached tri-state CLI canary gated on shape and readable prices.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import datetime
import json
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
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
from mcp_core.kit import bounded_attempt, polite_wait
from mcp_core.logging import log_event
from mcp_core.output_schema import apply_compact_output_schemas
from mcp_core.pacing import Pacer, host_cooldowns
from mcp_core.redact import redact_error_text as _redact
from mcp_core.resources import register_reference_resources
from mcp_core.transport.chrome_cdp import NavBlocked, PageLike, _check_final_host, open_page
from pydantic import Field

from perekrestok_connector import parser
from perekrestok_connector.models_output import (
    MetaOut,
    PerekrestokCardResponse,
    PerekrestokSearchItemOut,
    PerekrestokSearchResponse,
    PerekrestokSelfcheckResponse,
)
from perekrestok_connector.settings import get_settings
from perekrestok_connector.shape_reference import (
    CARD_REQUIRED_KEYS,
    SEARCH_REQUIRED_KEYS,
    missing_required_paths,
)

# START_BLOCK_RUNTIME_STATE
_settings = get_settings()

SERVER_VERSION = "2.12.0"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

ALLOWED_HOSTS = parser.ALLOWED_HOSTS
PAGE_HOSTS = parser.PAGE_HOSTS
SITE_BASE = parser.SITE_BASE
HOME_URL = parser.HOME_URL
API_BASE = parser.API_BASE

MAX_BODY_BYTES = _settings.max_body_bytes
TIMEOUT = _settings.timeout
_min_gap = _settings.min_gap
_SELFCHECK_QUERY = "молоко 3.2%"
_COOLDOWN_HOST = "www.perekrestok.ru"

mcp = FastMCP(
    name="perekrestok-connector",
    version=SERVER_VERSION,
    instructions=(
        "Perekrestok (www.perekrestok.ru) grocery catalog: paginated search and product cards "
        "via same-origin customer API inside the operator's Chrome over CDP (ServicePipe blocks "
        "anonymous HTTP). Everyday price_rub stays separate from conditional/Х5 Клуб card_price_rub; "
        "missing or OOS prices are null, never 0. Full field lists and error codes: "
        "`guide://<source>/<tool>` and `marketplace://errors`."
    ),
)

_cache: TTLCache = TTLCache(ttl_s=_settings.cache_ttl, max_entries=128)
_pacer = Pacer(_min_gap)
_cdp_lock = asyncio.Lock()
# END_BLOCK_RUNTIME_STATE


# START_BLOCK_BROWSER_SESSION
_HOME_WALL_CHECK_JS = """() => JSON.stringify({
    url: (location && location.href) || '',
    title: document.title || '',
    sp: (location && location.pathname && location.pathname.startsWith('/xpvnsulc/'))
        || /[?&]oirutpsp(?:ca|sc|id)=/i.test((location && location.search) || '')
        || /разверните картинку правильно/i.test((document.querySelector('h1')?.textContent || ''))
        || !!document.querySelector(
            'script[src*="servicepipe.tech"], script[src*="sp_rotated_captcha"], '
            + '#id_spinner, js-challenge-loader, #id_captcha_frame_div, #captcha-holder, #captcha_root'
        ),
})"""

_INPAGE_FETCH_JS = """async (args) => {
    const getAuth = () => {
        const m = (document.cookie || '').match(/(?:^|;\\s*)session=([^;]+)/);
        if (!m) return null;
        try {
            const obj = JSON.parse(decodeURIComponent(m[1]));
            return obj && obj.accessToken ? ('Bearer ' + obj.accessToken) : null;
        } catch (e) { return null; }
    };
    const headers = {'Accept': 'application/json'};
    if (args.body !== null) headers['Content-Type'] = 'application/json';
    const auth = getAuth();
    if (auth) headers['Auth'] = auth;
    const opts = {method: args.method, credentials: 'include', headers};
    if (args.body !== null) opts.body = JSON.stringify(args.body);
    const res = await fetch(args.url, opts);
    const meta = {
        status: res.status,
        url: res.url || args.url,
        retry_after: res.headers.get('Retry-After'),
    };
    if (meta.url && new URL(meta.url).pathname.startsWith('/xpvnsulc/')) {
        if (res.body) await res.body.cancel();
        return JSON.stringify({...meta, text: ''});
    }
    if (!res.body) {
        const text = await res.text();
        if (text.length > args.cap) return JSON.stringify({status: 0, url: meta.url, text: 'BODY_CAP_EXCEEDED'});
        return JSON.stringify({...meta, text});
    }
    const reader = res.body.getReader();
    let total = 0;
    const chunks = [];
    while (true) {
        const {done, value} = await reader.read();
        if (done) break;
        total += value.length;
        if (total > args.cap) {
            await reader.cancel();
            return JSON.stringify({status: 0, url: meta.url, text: 'BODY_CAP_EXCEEDED'});
        }
        chunks.push(value);
    }
    const buf = new Uint8Array(total);
    let off = 0;
    for (const c of chunks) { buf.set(c, off); off += c.length; }
    return JSON.stringify({...meta, text: new TextDecoder().decode(buf)});
}"""


@dataclass
class _BrowserSession:
    stack: AsyncExitStack
    page: PageLike | None = None
    error: Exception | None = None


_browser: ContextVar[_BrowserSession | None] = ContextVar("perekrestok_browser", default=None)


async def _polite_wait() -> None:
    """Space perekrestok.ru requests out via ``_min_gap`` (kept as a module seam)."""
    await polite_wait(_pacer, _min_gap)


def _check_cooldown() -> None:
    """Fast-fail before CDP fetches when a shared 429 cooldown is active."""
    entry = host_cooldowns().active(_COOLDOWN_HOST)
    if entry is not None and entry.remaining_s > 0.0:
        raise_tool_error(RateLimitedError("perekrestok", retry_after_s=round(entry.remaining_s, 1)))


def _mark_cdp_ok() -> None:
    """Recover pacer and clear host cooldown after a clean non-wall API response."""
    _pacer.record_success()
    host_cooldowns().clear(_COOLDOWN_HOST)


def _validation_row(row: dict[str, Any]) -> dict[str, Any]:
    """Build a temporary validation copy (never mutates public output fields)."""
    copy_row = dict(row)
    copy_row["in_stock"] = row.get("is_available")
    if copy_row.get("price_rub") is None and copy_row.get("card_price_rub") is not None:
        copy_row["price_rub"] = copy_row["card_price_rub"]
    return copy_row


@asynccontextmanager
async def _browser_session() -> AsyncIterator[None]:
    """Own one lazy tab on www.perekrestok.ru until dependent reads finish."""
    if _browser.get() is not None:
        yield
        return
    async with AsyncExitStack() as stack:
        token = _browser.set(_BrowserSession(stack))
        try:
            yield
        finally:
            _browser.reset(token)


def _raise_servicepipe() -> None:
    _pacer.record_refusal()
    raise_tool_error(
        ChallengeRequiredError(
            "Perekrestok requires user action: open https://www.perekrestok.ru/ in the scraping-profile "
            "Chrome, pass the ServicePipe check, then retry.",
            provider="perekrestok",
            challenge_type="servicepipe",
        )
    )


async def _session_page() -> PageLike:
    session = _browser.get()
    if session is None:
        raise RuntimeError("Perekrestok browser session is not active")
    if session.error is not None:
        raise session.error
    if session.page is None:
        await session.stack.enter_async_context(_cdp_lock)
        try:
            await _polite_wait()
            page = await session.stack.enter_async_context(
                open_page(HOME_URL, wait_ms=5500, allowed_hosts=ALLOWED_HOSTS, wait_for_dom_parsed=True)
            )
            _check_final_host(page.url, ALLOWED_HOSTS)
            raw_check = await asyncio.wait_for(page.evaluate(_HOME_WALL_CHECK_JS), timeout=15.0)
            check = json.loads(raw_check) if isinstance(raw_check, str) else {}
            raw_check_url = check.get("url") if isinstance(check, dict) else None
            raw_check_title = check.get("title") if isinstance(check, dict) else None
            check_url = raw_check_url if isinstance(raw_check_url, str) and raw_check_url else page.url
            check_title = raw_check_title if isinstance(raw_check_title, str) else ""
            if (isinstance(check, dict) and check.get("sp") is True) or parser.is_servicepipe_wall(
                "", url=check_url, title=check_title
            ):
                _raise_servicepipe()
            session.page = page
        except NavBlocked as exc:
            session.error = exc
            if exc.status == 429:
                _pacer.record_refusal()
                host_cooldowns().record("www.perekrestok.ru", 60.0, reason="rate_limited", status_code=429)
                raise_tool_error(RateLimitedError("perekrestok", retry_after_s=60.0))
            _pacer.record_refusal()
            raise_tool_error(
                TransportDownError(
                    f"Perekrestok navigation blocked (HTTP {exc.status}). Open https://www.perekrestok.ru/ "
                    "in the scraping-profile Chrome, pass any ServicePipe check, then retry."
                )
            )
        except Exception as exc:
            session.error = exc
            raise
    return session.page


async def _cdp_fetch(method: str, url: str, body: dict[str, Any] | None, ctx: Context | None) -> tuple[int, str, str]:
    """Run one body-capped same-origin ``fetch()`` inside the operator's Chrome."""
    _ = ctx
    if _browser.get() is None:
        async with _browser_session():
            return await _cdp_fetch(method, url, body, ctx)

    async def _attempt() -> tuple[int, str, str]:
        page = await _session_page()
        await _polite_wait()
        raw = await asyncio.wait_for(
            page.evaluate(_INPAGE_FETCH_JS, {"method": method, "url": url, "body": body, "cap": MAX_BODY_BYTES}),
            timeout=max(5.0, float(TIMEOUT)),
        )
        result = json.loads(raw) if isinstance(raw, str) else raw
        raw_url = result.get("url") if isinstance(result, dict) else None
        final_url = raw_url if isinstance(raw_url, str) and raw_url else url
        _check_final_host(final_url, ALLOWED_HOSTS)
        status = int(result.get("status") or 0) if isinstance(result, dict) else 0
        raw_text = result.get("text") if isinstance(result, dict) else ""
        text = raw_text if isinstance(raw_text, str) else ""
        if status == 429:
            delay = parse_retry_after(result.get("retry_after")) or 60.0
            _pacer.record_refusal()
            host_cooldowns().record("www.perekrestok.ru", delay, reason="rate_limited", status_code=429)
            raise_tool_error(RateLimitedError("perekrestok", retry_after_s=delay))
        return status, text, final_url

    try:
        return await bounded_attempt(_attempt(), timeout_s=max(5.0, float(TIMEOUT) + 10.0))
    except TimeoutError:
        raise_tool_error(UpstreamTimeoutError(f"Perekrestok CDP request timed out after {TIMEOUT}s"))


def _decode_api_response(
    status: int,
    text: str,
    final_url: str,
    *,
    allow_not_found: bool = False,
) -> dict[str, Any]:
    """Validate HTTP status, ServicePipe markers and JSON body shape."""
    if parser.is_servicepipe_wall(text, url=final_url):
        _raise_servicepipe()
    if text == "BODY_CAP_EXCEEDED":
        raise_tool_error(TransportDownError("Perekrestok response exceeded MAX_BODY_BYTES cap"))
    if status == 429:
        _pacer.record_refusal()
        host_cooldowns().record("www.perekrestok.ru", 60.0, reason="rate_limited", status_code=429)
        raise_tool_error(RateLimitedError("perekrestok", retry_after_s=60.0))

    parsed: Any = None
    if text.strip().startswith("{"):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = None

    if allow_not_found and (status == 404 or parser.is_not_found_payload(parsed)):
        raise_tool_error(NotFoundError("Perekrestok product card not found (HTTP 404)."))
    if status in (401, 403) or status >= 500 or status == 0:
        _pacer.record_refusal()
        raise_tool_error(
            TransportDownError(
                f"Perekrestok API refused the request (HTTP {status}). Open https://www.perekrestok.ru/ "
                "in the scraping-profile Chrome, pass any ServicePipe check, then retry."
            )
        )
    if status != 200:
        raise_tool_error(TransportDownError(f"Perekrestok API returned unexpected HTTP {status}"))
    if not isinstance(parsed, dict):
        raise_tool_error(ParserDriftError("Perekrestok API returned non-JSON payload without challenge evidence"))
    return parsed


def _validate_search_items(items: list[PerekrestokSearchItemOut], raw_feed: dict[str, Any]) -> list[str]:
    """Run shared item validation while gating ``no_prices_on_page`` on in-stock items."""
    all_dicts = [it.model_dump() for it in items]
    in_stock_dicts = [d for d in all_dicts if d.get("is_available") is not False]
    warnings: list[str] = R.validate_items(
        [_validation_row(d) for d in all_dicts], require_title=True, absent_price=None
    )
    if all_dicts and not in_stock_dicts:
        warnings.append("info:all_out_of_stock: all returned Perekrestok items are currently out of stock")
    elif in_stock_dicts:
        has_any_price = any(
            d.get("price_rub") is not None or d.get("card_price_rub") is not None for d in in_stock_dicts
        )
        if not has_any_price:
            warnings.append("no_prices_on_page: none of the in-stock items carried a readable price")
        elif not any(d.get("price_rub") is not None for d in in_stock_dicts):
            warnings.append(
                "info:card_price_only: in-stock items expose only conditional X5 Club/promo prices; price_rub kept null"
            )
    drift = R.shape_drift_warning(raw_feed, ((key,) for key in SEARCH_REQUIRED_KEYS), source="perekrestok_search")
    if drift:
        warnings.append(drift)
    return R.bound_warnings(warnings)


# END_BLOCK_BROWSER_SESSION


# START_BLOCK_MCP_TOOLS
@mcp.tool(
    name="perekrestok_search",
    annotations=ToolAnnotations(
        title="Perekrestok Search",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def perekrestok_search(
    query: Annotated[
        str,
        Field(min_length=1, max_length=200, description="Grocery search text, e.g. 'молоко 3.2%' or 'кофе молотый'"),
    ],
    page: Annotated[int, Field(default=1, ge=1, le=20, description="1-based page number (1..20).")] = 1,
    limit: Annotated[int, Field(default=20, ge=1, le=48, description="Items per page (1..48).")] = 20,
    sort: Annotated[
        str,
        Field(
            default="relevance",
            description="Sort order: 'relevance', 'price_asc', 'price_desc', 'rating', or 'discount'.",
        ),
    ] = "relevance",
    ctx: Context | None = None,
) -> PerekrestokSearchResponse:
    """Search Perekrestok (www.perekrestok.ru) grocery catalog via Chrome CDP.

    Prices convert upstream integer kopecks to rubles; price_rub is the everyday
    single-unit price (None when absent, OOS, or conditional-only — never 0).
    Conditional/Х5 Клуб prices stay in card_price_rub; weighted goods keep unit='кг'.

    Full field list and error codes: `guide://perekrestok/perekrestok_search`.
    """
    log_event("perekrestok_search.start", query=query[:60], page=page, limit=limit, sort=sort)
    try:
        cleaned = query.strip()
        if not cleaned:
            raise_tool_error(BadRequestError("query must contain non-whitespace characters"))
        if sort not in parser.SORT_MAP:
            raise_tool_error(BadRequestError(f"unsupported sort {sort!r}; choose from {sorted(parser.SORT_MAP)}"))

        cache_key = ("search", cleaned, page, limit, sort)
        cached = _cache.get(cache_key)
        if cached is not None:
            payload, tier = cached, "cache"
        else:
            _check_cooldown()
            body = parser.build_search_body(cleaned, page=page, limit=limit, sort=sort)
            status, text, final_url = await _cdp_fetch("POST", parser.FEED_URL, body, ctx)
            payload = _decode_api_response(status, text, final_url)
            _mark_cdp_ok()
            tier = "cdp"

        content = payload.get("content")
        if not isinstance(content, dict) or not isinstance(content.get("items"), list):
            raise_tool_error(ParserDriftError("Perekrestok feed response lacks content.items — upstream shape moved"))

        items, has_next = parser.parse_search_feed(payload, limit=limit)
        if not content["items"]:
            result = PerekrestokSearchResponse(
                query=cleaned, page=page, has_next_page=False, tier_used=tier, count=0, items=[]
            )
            attached = R.attach_meta(
                result.model_dump(by_alias=True, exclude={"meta"}),
                ["info:no_results: Perekrestok returned zero matches for this query"],
                source="perekrestok_search",
            )
            result.meta = MetaOut(**attached["_meta"])
            if tier == "cdp" and result.meta.healthy:
                _cache.set(cache_key, payload)
            return result

        warnings = _validate_search_items(items, payload)
        result = PerekrestokSearchResponse(
            query=cleaned, page=page, has_next_page=has_next, tier_used=tier, count=len(items), items=items
        )
        attached = R.attach_meta(
            result.model_dump(by_alias=True, exclude={"meta"}), warnings, source="perekrestok_search"
        )
        result.meta = MetaOut(**attached["_meta"])
        # R-CACHE-VALIDATED: cache only validated healthy feeds.
        if tier == "cdp" and result.meta.healthy:
            _cache.set(cache_key, payload)
        return result
    except ToolError:
        raise
    except Exception as exc:
        log_event("perekrestok_search.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"perekrestok_search failed: {exc}"))


@mcp.tool(
    name="perekrestok_card",
    annotations=ToolAnnotations(
        title="Perekrestok Product Card",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def perekrestok_card(
    product_id_or_url: Annotated[
        str,
        Field(
            min_length=1,
            max_length=400,
            description="Perekrestok positive numeric PLU (e.g. '2059346') or perekrestok.ru /product/...--<plu> URL",
        ),
    ],
    ctx: Context | None = None,
) -> PerekrestokCardResponse:
    """Fetch one Perekrestok (www.perekrestok.ru) product card via Chrome CDP.

    price_rub is the everyday single-unit price in rubles (None when absent, OOS,
    or conditional-only — never 0). Conditional/Х5 Клуб prices stay in card_price_rub;
    reviewer personal names are never read or returned.

    Full field list and error codes: `guide://perekrestok/perekrestok_card`.
    """
    log_event("perekrestok_card.start", input=product_id_or_url[:80])
    try:
        product_id = parser.extract_product_id(product_id_or_url)
        if product_id is None:
            raise_tool_error(
                BadRequestError(
                    f"could not extract a Perekrestok PLU from {product_id_or_url!r}; "
                    "pass a positive 2..12-digit PLU (e.g. '2059346') or a perekrestok.ru /product/...--<plu> URL"
                )
            )
        api_url = parser.build_card_api_url(product_id)
        cache_key = ("card", product_id)
        cached = _cache.get(cache_key)
        if cached is not None:
            payload, tier = cached, "cache"
        else:
            _check_cooldown()
            status, text, final_url = await _cdp_fetch("GET", api_url, None, ctx)
            payload = _decode_api_response(status, text, final_url, allow_not_found=True)
            _mark_cdp_ok()
            tier = "cdp"

        if not isinstance(payload.get("content"), dict):
            raise_tool_error(ParserDriftError("Perekrestok card payload has no content object — upstream shape moved"))

        try:
            result, card_warnings = parser.parse_card_payload(payload, requested_id=product_id, tier=tier)
        except ValueError as exc:
            raise_tool_error(ParserDriftError(str(exc)))
        if result.title is None and result.price_rub is None and result.card_price_rub is None:
            raise_tool_error(
                ParserDriftError("Perekrestok card has neither title nor price — upstream shape may have moved")
            )

        card_dict = result.model_dump(by_alias=True, exclude={"meta"})
        drift = R.shape_drift_warning(payload, ((key,) for key in CARD_REQUIRED_KEYS), source="perekrestok_card")
        all_warnings = [*R.validate_offer(_validation_row(card_dict)), *card_warnings]
        if drift:
            all_warnings.append(drift)
        attached = R.attach_meta(card_dict, R.bound_warnings(all_warnings), source="perekrestok_card")
        result.meta = MetaOut(**attached["_meta"])
        if tier == "cdp" and result.meta.healthy:
            _cache.set(cache_key, payload)
        return result
    except ToolError:
        raise
    except Exception as exc:
        log_event("perekrestok_card.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"perekrestok_card failed: {exc}"))


# END_BLOCK_MCP_TOOLS


# START_BLOCK_SELFCHECK
def _tool_error_code(exc: ToolError) -> str:
    try:
        data = json.loads(str(exc))
    except ValueError:
        return ""
    return str(data.get("error") or "") if isinstance(data, dict) else ""


async def _probe_search(ctx: Context | None) -> tuple[dict[str, Any], str | None]:
    """Run uncached feed canary and return ``(check_entry, live_plu_or_none)``."""
    baseline = "cdp-perekrestok-feed-v1"
    body = parser.build_search_body(_SELFCHECK_QUERY, page=1, limit=12, sort="relevance")
    try:
        async with asyncio.timeout(90):
            status, text, final_url = await _cdp_fetch("POST", parser.FEED_URL, body, ctx)
            payload = _decode_api_response(status, text, final_url)
            _mark_cdp_ok()
    except TimeoutError:
        return R.selfcheck_entry("inconclusive", baseline=baseline, reason="timeout", notes=["feed exceeded 90s"]), None
    except ToolError as exc:
        if _tool_error_code(exc) == "challenge_required":
            return (
                R.selfcheck_entry(
                    "inconclusive", baseline=baseline, reason="blocked", notes=["ServicePipe challenge on perekrestok"]
                ),
                None,
            )
        return R.selfcheck_error_entry(exc, baseline=baseline), None
    except Exception as exc:
        return R.selfcheck_error_entry(exc, baseline=baseline), None

    content = payload.get("content")
    if not isinstance(content, dict) or not isinstance(content.get("items"), list):
        return R.selfcheck_entry(
            "drift", baseline=baseline, reason="shape_drift", notes=["content.items missing"]
        ), None
    if not content["items"]:
        return (
            R.selfcheck_entry(
                "inconclusive",
                baseline=baseline,
                reason="baseline_gone",
                notes=[f"canary query {_SELFCHECK_QUERY!r} returned zero items"],
            ),
            None,
        )

    missing = missing_required_paths(R.shape_signature(payload), SEARCH_REQUIRED_KEYS)
    if missing:
        return (
            R.selfcheck_entry(
                "drift", baseline=baseline, reason="shape_drift", notes=[f"missing keys: {', '.join(missing)}"]
            ),
            None,
        )

    items, _ = parser.parse_search_feed(payload, limit=12)
    in_stock = [it for it in items if it.is_available is not False]
    priced = [it for it in in_stock if it.price_rub is not None]
    if reason := R.price_gate(len(in_stock) or len(items), len(priced)):
        return (
            R.selfcheck_entry(
                "drift",
                baseline=baseline,
                reason=reason,
                priced=0,
                notes=["no in-stock item carried readable price_rub"],
            ),
            None,
        )

    warnings = _validate_search_items(items, payload)
    blocking = [w for w in warnings if not w.startswith("info:")]
    if blocking:
        return (
            R.selfcheck_entry(
                "drift", baseline=baseline, reason="parse_smoke_failed", priced=len(priced), notes=blocking[:4]
            ),
            None,
        )

    live_plu = next((it.product_id for it in priced if it.product_id), None)
    return (
        R.selfcheck_entry(
            "healthy", baseline=baseline, priced=len(priced), notes=[f"{len(items)} items parsed from customer feed"]
        ),
        live_plu,
    )


async def _probe_card(plu: str, ctx: Context | None) -> dict[str, Any]:
    """Run uncached card canary against a live PLU supplied by ``_probe_search``."""
    baseline = "cdp-perekrestok-card-v1"
    api_url = parser.build_card_api_url(plu)
    try:
        async with asyncio.timeout(90):
            status, text, final_url = await _cdp_fetch("GET", api_url, None, ctx)
            payload = _decode_api_response(status, text, final_url, allow_not_found=True)
            _mark_cdp_ok()
    except TimeoutError:
        return R.selfcheck_entry("inconclusive", baseline=baseline, reason="timeout", notes=["card exceeded 90s"])
    except ToolError as exc:
        code = _tool_error_code(exc)
        if code == "challenge_required":
            return R.selfcheck_entry(
                "inconclusive", baseline=baseline, reason="blocked", notes=["ServicePipe challenge on card"]
            )
        if code == "not_found":
            return R.selfcheck_entry(
                "inconclusive", baseline=baseline, reason="baseline_gone", notes=[f"PLU {plu} 404"]
            )
        return R.selfcheck_error_entry(exc, baseline=baseline)
    except Exception as exc:
        return R.selfcheck_error_entry(exc, baseline=baseline)

    if not isinstance(payload.get("content"), dict):
        return R.selfcheck_entry("drift", baseline=baseline, reason="shape_drift", notes=["content object missing"])

    missing = missing_required_paths(R.shape_signature(payload), CARD_REQUIRED_KEYS)
    if missing:
        return R.selfcheck_entry(
            "drift", baseline=baseline, reason="shape_drift", notes=[f"missing keys: {', '.join(missing)}"]
        )

    try:
        card, card_warnings = parser.parse_card_payload(payload, requested_id=plu, tier="cdp")
    except ValueError as exc:
        return R.selfcheck_entry("drift", baseline=baseline, reason="parse_smoke_failed", notes=[str(exc)])
    if reason := R.price_gate(1, 1 if card.price_rub is not None else 0):
        return R.selfcheck_entry(
            "drift", baseline=baseline, reason=reason, priced=0, notes=["card has no everyday price"]
        )

    card_dict = card.model_dump(by_alias=True, exclude={"meta"})
    blocking = [w for w in [*R.validate_offer(_validation_row(card_dict)), *card_warnings] if not w.startswith("info:")]
    if blocking:
        return R.selfcheck_entry("drift", baseline=baseline, reason="parse_smoke_failed", priced=1, notes=blocking[:4])

    return R.selfcheck_entry("healthy", baseline=baseline, priced=1, notes=[f"PLU {plu} card parsed cleanly"])


# CLI-only drift canary: ``marketplace-mcp doctor`` imports and calls
# perekrestok_selfcheck() directly. Deliberately NOT registered as an MCP tool.
async def perekrestok_selfcheck(ctx: Context | None = None) -> PerekrestokSelfcheckResponse:
    """Uncached tri-state structural canary for Perekrestok (perekrestok.ru); not an MCP tool."""
    log_event("perekrestok_selfcheck.start")
    try:
        async with _browser_session():
            search_check, live_plu = await _probe_search(ctx)
            checks: dict[str, dict[str, Any]] = {"search": search_check}
            if search_check.get("state") == "healthy" and live_plu:
                checks["card"] = await _probe_card(live_plu, ctx)
                required: tuple[str, ...] = ("search", "card")
            else:
                checks["card"] = R.selfcheck_entry(
                    "inconclusive",
                    baseline="cdp-perekrestok-card-v1",
                    reason="skipped",
                    notes=["skipped because search canary did not supply a healthy live PLU"],
                )
                required = ("search",)
        result_dict = R.selfcheck_result(
            "perekrestok",
            checks,
            required=required,
            server_version=SERVER_VERSION,
            server_started_at=SERVER_STARTED_AT,
            process_id=None,
        )
        result = PerekrestokSelfcheckResponse(**result_dict)
        log_event("perekrestok_selfcheck.done", status=result.status)
        return result
    except ToolError:
        raise
    except Exception as exc:
        log_event("perekrestok_selfcheck.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"perekrestok_selfcheck failed: {exc}"))


# END_BLOCK_SELFCHECK

apply_compact_output_schemas(mcp)
register_reference_resources(mcp)
