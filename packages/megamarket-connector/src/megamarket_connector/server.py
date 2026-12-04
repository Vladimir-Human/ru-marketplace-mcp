"""Megamarket MCP connector.

Megamarket gates its whole site behind ServicePipe: the internal mobile API
accepts requests and returns valid JSON, but the JSON is always
``{"error": "Произошла ошибка. Попробуйте отключить VPN…", "code": 7}`` — an
IP-reputation refusal echoed back with your own address. No fingerprint clears
it; the fix is the same as Ozon's: run the fetch inside a browser that has
already passed the ServicePipe JS challenge, over CDP. In that browser the
mobile API answers real catalog JSON.

Verified live July 2026 from a datacenter IP (docs/ANTI_BOT.md):
  - ``POST /api/mobile/v1/catalogService/catalog/search`` — code 7 IP echo
  - homepage ships a ServicePipe JS challenge (``X-SP-CRID``)

The CDP route needs verification from the operator's machine: these endpoints
were probed anonymously and documented, but the in-browser fetch shape is the
part only a passed-challenge session can confirm. Run megamarket_selfcheck
from your Chrome first — its verdict tells you which case you are in.

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC.
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose Megamarket search and cards from its mobile catalog API.
# SCOPE: Read-only single-tab browser fetches; delivery context; explicit browser/ServicePipe refusals.
# INVARIANTS: One home load per uncached search/selfcheck; same-tab hidden-redirect fallback; preserve caps/caches.
# INVARIANTS: Reject failures before success pacing/cache; 401/403/429 stop with cooldown; /xpvnsulc/ needs a human.
# DEPENDS: FastMCP; mcp_core CDP/cache/pacing/kit; models_output; settings; shape_reference.
# LINKS: M-MEGAMARKET; M-KIT; M-COMPARE; M-MARKETPLACE; R-CDP-HOST-PAUSE; R-MEGAMARKET-ONE-LOAD; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; packages/megamarket-connector/tests; M-SOURCES; R-NAV-HOSTS.invariant; R-CDP-QUEUE-CREDIT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _browser_session / _session_page: Lazily own one tab and source lock for dependent reads.
# _check_browser_response: Map browser refusals and the human check before any further request.
# _raise_if_host_pause: Keep host pauses, refusals, challenges and host-policy failures out of degrade.
# _post: Issue browser API reads; cache only envelopes without explicit failures.
# _raise_failed_envelope: Distinguish not-found, refusal/service failures and malformed errors.
# _resolve_address_id: Resolve delivery context; profile access requires opt-in.
# _final_catalog_url / _navigate_catalog: Fetch redirect metadata; navigate the same tab only if hidden.
# _is_ip_block: Detect code-7 ServicePipe refusals rather than treating them as data.
# megamarket_search: Normalize paginated mobile catalog offers and drift states,
#                    plus a runtime shape-drift warning when a required key family vanishes.
# megamarket_card: Read one goods envelope with nullable price/stock fields.
# megamarket_selfcheck: Diagnose operator transport/parser health; not an MCP tool.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import datetime
import json
import os
import re
import urllib.parse
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Annotated, Any

from fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations
from mcp_core import resilience as R
from mcp_core.cache import TTLCache
from mcp_core.challenge import classify_non_json_response, detect_challenge_url
from mcp_core.errors import (
    BadRequestError,
    ChallengeRequiredError,
    ConnectorError,
    ErrorCode,
    NotFoundError,
    ParserDriftError,
    ToolError,
    TransportDownError,
    raise_tool_error,
    raise_tool_error_from,
)
from mcp_core.http import parse_retry_after
from mcp_core.kit import blocked_error, bounded_attempt, host_checked_id, page_link, polite_wait
from mcp_core.logging import log_event
from mcp_core.output_schema import apply_compact_output_schemas
from mcp_core.pacing import Pacer, host_cooldowns
from mcp_core.redact import redact_error_text as _redact
from mcp_core.resources import register_reference_resources
from mcp_core.sources import BY_NAME
from mcp_core.transport.chrome_cdp import NavBlocked, NavigationPolicyError, PageLike, _check_final_host, open_page
from pydantic import Field, ValidationError

from megamarket_connector.models_output import (
    MegamarketCardResponse,
    MegamarketSearchItemOut,
    MegamarketSearchResponse,
    MegamarketSelfcheckResponse,
    MetaOut,
)
from megamarket_connector.settings import get_settings
from megamarket_connector.shape_reference import SEARCH_REQUIRED_FAMILIES, missing_required_families

_settings = get_settings()

SERVER_VERSION = "2.12.0"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

ALLOWED_HOSTS = BY_NAME["megamarket"].page_hosts
SITE_BASE = "https://megamarket.ru"
API_BASE = f"{SITE_BASE}/api/mobile/v1"

TIMEOUT = _settings.timeout
MAX_BODY_BYTES = _settings.max_body_bytes
_min_gap = _settings.min_gap

_ITEM_ID_RE = re.compile(r"(?:^|/|-|_)(\d{5,})(?:_\d+)?/?$")
_BARE_ITEM_ID_RE = re.compile(r"(\d+)(?:_\d+)?")

# The mobile API selects its response shape by requestVersion, and pages by
# limit/offset rather than a page number. Both values and the field names below
# come from the maintained xob0t/mmparser, which drives the same endpoint.
_REQUEST_VERSION = 10
_PAGE_SIZE = 44

# Resolved once per process and reused. Megamarket needs a delivery address to
# decide which offers exist at all, so this is not an optional refinement — see
# _resolve_address_id.
_ADDRESS = _settings.address
_address_id: str | None = None
_address_resolved = False
_address_cache: dict[str, tuple[str | None, str | None]] = {}
# Which of the three sources produced the address: "profile" | "suggest" |
# "none". _address_warnings() turns it into _meta warnings only for the states
# that change what the prices mean (the opted-in profile read, or nothing
# resolved); the default suggest path stays warning-free and healthy. The raw
# addressId itself never leaves the process.
_address_source: str | None = None
# Bound at import from settings and consulted at call time through this module
# global — the same seam _min_gap uses — so a test can flip the privacy posture
# without rebuilding the settings object.
_USE_PROFILE_ADDRESS = _settings.use_profile_address


def _address_cache_key() -> str:
    """Return a non-secret identity for the currently attached Chrome profile."""
    host = os.environ.get("CHROME_CDP_HOST", "127.0.0.1").strip()
    port = os.environ.get("CHROME_CDP_PORT", "9222").strip()
    profile = os.environ.get("CHROME_SCRAPING_PROFILE", "").strip()
    return f"{host}:{port}|{profile}"


mcp = FastMCP(
    name="megamarket-connector",
    version=SERVER_VERSION,
    instructions=(
        "Megamarket catalog: search and product cards. Every read runs in the "
        "operator's own Chrome over CDP — ServicePipe blocks the mobile API by "
        "IP reputation, so there is no anonymous tier. Start with "
        "megamarket_search; megamarket_card takes a goods id or product URL. "
        "Every tool's full field list and error codes are MCP resources (`guide://<source>/<tool>`); all error codes together are `marketplace://errors`."
    ),
)

_cache: TTLCache = TTLCache(ttl_s=_settings.cache_ttl, max_entries=128)
# R-CACHE-VALIDATED: the public tools store these responses after their own validation.
_TOOL_VALIDATED_PATHS = ("/catalogService/catalog/search", "/catalogService/productCardMainInfo/get")
_pacer = Pacer(_min_gap)
_cdp_lock = asyncio.Lock()


async def _polite_wait() -> None:
    """Space requests out via ``_min_gap`` (kept as a module seam for tests)."""
    await polite_wait(_pacer, _min_gap)


def _extract_item_id(raw: str) -> str | None:
    """Pull a positive goods id out of a megamarket.ru URL or a bare numeric/offer id."""
    match = _BARE_ITEM_ID_RE.fullmatch(raw.strip())
    item_id = (
        match.group(1)
        if match
        else host_checked_id(raw, hosts=ALLOWED_HOSTS, path_re=_ITEM_ID_RE, bare_re=_BARE_ITEM_ID_RE)
    )
    if not item_id or not item_id.isascii() or not item_id.isdigit() or len(item_id) > 64 or int(item_id) <= 0:
        return None
    return item_id


# START_BLOCK_BROWSER_SESSION
@dataclass
class _BrowserSession:
    stack: AsyncExitStack
    page: PageLike | None = None
    error: Exception | None = None


_browser: ContextVar[_BrowserSession | None] = ContextVar("megamarket_browser", default=None)


@asynccontextmanager
async def _browser_session() -> AsyncIterator[None]:
    """Own one lazy tab and the source lock until all dependent reads finish."""
    if _browser.get() is not None:
        yield
        return
    async with AsyncExitStack() as stack:
        token = _browser.set(_BrowserSession(stack))
        try:
            yield
        finally:
            _browser.reset(token)


async def _session_page() -> PageLike:
    session = _browser.get()
    if session is None:
        raise RuntimeError("Megamarket browser session is not active")
    if session.error is not None:
        raise session.error
    if session.page is None:
        await session.stack.enter_async_context(_cdp_lock)
        try:
            await _polite_wait()
            session.page = await session.stack.enter_async_context(
                open_page(f"{SITE_BASE}/", wait_ms=4000, allowed_hosts=ALLOWED_HOSTS)
            )
            _check_browser_response(200, session.page.url)
        except asyncio.CancelledError:
            session.error = TimeoutError("Megamarket home-page load was interrupted")
            raise
        except Exception as exc:
            session.error = exc
            if isinstance(exc, NavBlocked):
                _check_browser_response(exc.status, exc.final_url)
            raise
    return session.page


def _check_browser_response(status: int | None, url: str = "", retry_after: str | None = None) -> None:
    """R-MEGAMARKET-ONE-LOAD: distinguish a human check from a standing refusal."""
    if url:
        _check_final_host(url, ALLOWED_HOSTS)
    if match := detect_challenge_url(url):
        _pacer.record_refusal()
        raise_tool_error(
            ChallengeRequiredError(
                f"Megamarket requires a browser check ({match.reason}).",
                provider="megamarket",
                challenge_type=match.challenge_type,
            )
        )
    if status in (401, 403, 429):
        _pacer.record_refusal()
        delay = parse_retry_after(retry_after)
        cooldown_s = 1200.0 if delay is None else delay
        if status == 429 and cooldown_s > 0:
            host_cooldowns().record("megamarket.ru", cooldown_s, reason="rate_limited", status_code=429)
        raise_tool_error(
            ConnectorError(
                ErrorCode.RATE_LIMITED,
                f"Megamarket refused this browser (HTTP {status}); its refusal page has nothing to pass. "
                "Such refusals lift by themselves: on 2026-11-16 one still held after 2.5 hours, refusing the first "
                "page load of a call. Call again after retry_after_s.",
                provider="megamarket",
                status_code=status,
                retry_after_s=1200 if delay is None else delay,
            )
        )


# END_BLOCK_BROWSER_SESSION


async def _cdp_post_json(api_path: str, body: dict[str, Any], ctx: Context | None) -> tuple[int, str]:
    """POST JSON to the mobile API from inside the operator's Chrome.

    The fetch carries the browser's ServicePipe cookies natively
    (``credentials: 'include'``), which is the whole reason this tier exists.
    Serialized via _cdp_lock; body-capped like any HTTP read.
    """
    url = f"{API_BASE}{api_path}"

    if _browser.get() is None:
        async with _browser_session():
            return await _cdp_post_json(api_path, body, ctx)

    async def _attempt() -> tuple[int, str]:
        page = await _session_page()
        await _polite_wait()
        raw = await asyncio.wait_for(
            page.evaluate(
                """async (args) => {
                        const res = await fetch(args.url, {
                            method: 'POST',
                            credentials: 'include',
                            headers: {'Content-Type': 'application/json', 'Accept': 'application/json'},
                            body: JSON.stringify(args.body)
                        });
                        const metadata = {status: res.status, url: res.url,
                            retry_after: res.headers.get('Retry-After')};
                        if (res.url && new URL(res.url).pathname.startsWith('/xpvnsulc/')) {
                            if (res.body) await res.body.cancel();
                            return JSON.stringify({...metadata, text: ''});
                        }
                        const reader = res.body.getReader();
                        let total = 0;
                        let chunks = [];
                        while (true) {
                            const {done, value} = await reader.read();
                            if (done) break;
                            total += value.length;
                            if (total > args.cap) {
                                return JSON.stringify({status: 0, text: 'BODY_CAP_EXCEEDED'});
                            }
                            chunks.push(value);
                        }
                        const buf = new Uint8Array(total);
                        let off = 0;
                        for (const c of chunks) { buf.set(c, off); off += c.length; }
                        const text = new TextDecoder().decode(buf);
                        return JSON.stringify({...metadata, text: text});
                    }""",
                {"url": url, "body": body, "cap": MAX_BODY_BYTES},
            ),
            timeout=30.0,
        )
        result = json.loads(raw) if isinstance(raw, str) else raw
        if not _is_code7_text(result["text"]):  # code 7 keeps its ServicePipe verdict in _post
            _check_browser_response(result["status"], result.get("url", url), result.get("retry_after"))
        return result["status"], result["text"]

    try:
        return await bounded_attempt(_attempt(), timeout_s=max(0.01, float(TIMEOUT)))
    except TimeoutError:
        return 0, f"CDP timeout after {TIMEOUT}s"


def _is_ip_block(payload: Any) -> bool:
    """The code-7 VPN/IP refusal is a transport verdict, not data."""
    if not isinstance(payload, dict):
        return False
    return payload.get("code") in (7, "7")


def _is_code7_text(text: object) -> bool:
    try:
        return _is_ip_block(json.loads(text)) if isinstance(text, str) else False
    except ValueError:
        return False


def _blocked_error(detail: str = "") -> TransportDownError:
    """The refusal error, with the pacer's standing-block hint (mcp_core.kit)."""
    message = (
        "Megamarket refused the session by IP reputation (ServicePipe code 7). "
        "Open megamarket.ru in the Chrome scraping profile, let the challenge pass, then retry; "
        "a Russian residential IP for that browser is the durable fix."
    )
    return blocked_error(message, pacer=_pacer, detail=detail)


def _raise_if_host_pause(exc: Exception) -> None:
    """Re-raise browser refusals, challenges and policy failures; keep ordinary degrade.

    R-CDP-HOST-PAUSE and R-MEGAMARKET-ONE-LOAD: a refused dependency must
    never turn into a weaker search, another request or a cached no-address verdict.
    """
    if isinstance(exc, NavigationPolicyError):
        raise exc
    if not isinstance(exc, ToolError):
        return
    try:
        payload = json.loads(str(exc))
    except json.JSONDecodeError:
        return
    if isinstance(payload, dict) and (
        (payload.get("error") == "rate_limited" and payload.get("retry_after_s") is not None)
        or payload.get("error") == "challenge_required"
        or "ServicePipe code 7" in str(payload.get("message", ""))
    ):
        raise exc


def _raise_failed_envelope(payload: dict[str, Any], what: str) -> None:
    """Reject API failures before they can be cached or parsed as catalog data."""
    errors = payload.get("errors") or payload.get("error")
    if payload.get("success") is not False and not errors:
        return

    entries = errors if isinstance(errors, list) else [errors] if errors else []
    if any(not isinstance(entry, (dict, str)) for entry in entries):
        raise_tool_error(ParserDriftError(f"Megamarket {what} failure carried malformed errors"))
    entries = [payload, *entries]
    codes: list[str] = []
    messages: list[str] = []
    for entry in entries:
        if isinstance(entry, str):
            messages.append(entry)
            continue
        for key in ("code", "status", "statusCode"):
            value = entry.get(key)
            if isinstance(value, (str, int)) and not isinstance(value, bool):
                codes.append(str(value))
        for key in ("message", "error", "description"):
            value = entry.get(key)
            if isinstance(value, str):
                messages.append(value)
    detail = _redact("; ".join([*codes, *messages]))

    # Preserve the existing ServicePipe/HTTP refusal verdict and pacing even
    # when the API puts the refusal inside an HTTP-200 errors envelope.
    if any(_is_ip_block(entry) for entry in entries):
        _pacer.record_refusal()
        raise_tool_error(_blocked_error(detail))
    for code in codes:
        if code in ("401", "403", "429"):
            _check_browser_response(int(code))
    if "404" in codes or re.search(r"(?:^|[\s_-])not[\s_-]*found\b|не\s+найден", detail, re.IGNORECASE):
        raise_tool_error(NotFoundError(f"Megamarket {what} not found: {detail[:200]}"))
    if not detail.strip():
        raise_tool_error(ParserDriftError(f"Megamarket {what} reported failure without recognizable error details"))
    raise_tool_error(TransportDownError(f"Megamarket {what} API failed: {detail[:200]}"))


def _post_cache_key(api_path: str, body: dict[str, Any]) -> str:
    return f"{api_path}:{json.dumps(body, sort_keys=True, ensure_ascii=False)}"


def _store_validated(api_path: str, body: dict[str, Any], payload: dict[str, Any]) -> None:
    """Cache a tool response that passed validation, unless it came from the cache."""
    key = _post_cache_key(api_path, body)
    if _cache.get(key) is None:
        _cache.set(key, payload)


async def _post(api_path: str, body: dict[str, Any], ctx: Context | None, what: str) -> dict[str, Any]:
    """POST through CDP and unwrap the envelope, mapping failures to the taxonomy."""
    cache_key = _post_cache_key(api_path, body)
    cached = _cache.get(cache_key)
    if cached is not None:
        return cached
    async with _cache.single_flight(cache_key):
        cached = _cache.get(cache_key)
        if cached is not None:
            return cached
        try:
            status, text = await _cdp_post_json(api_path, body, ctx)
        except NavBlocked as exc:
            _check_browser_response(exc.status, exc.final_url)
            raise_tool_error(TransportDownError(f"Megamarket navigation blocked (HTTP {exc.status})."))
        if status != 200:
            if _is_code7_text(text):
                _pacer.record_refusal()
                raise_tool_error(_blocked_error(text))
            _check_browser_response(status)
            raise_tool_error(TransportDownError(f"Megamarket {what} fetch failed: HTTP {status}. {text[:120]}"))
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            if err := classify_non_json_response(text, provider="megamarket", what=what):
                _pacer.record_refusal()
                raise_tool_error(err)
            raise_tool_error(ParserDriftError(f"non-JSON {what} body; preview: {text[:200]}"))
        if _is_ip_block(payload):
            _pacer.record_refusal()
            raise_tool_error(_blocked_error(str(payload)[:200]))
        if not isinstance(payload, dict):
            raise_tool_error(ParserDriftError(f"{what} payload is not a JSON object"))
        _raise_failed_envelope(payload, what)
        _pacer.record_success()
        if api_path not in _TOOL_VALIDATED_PATHS:
            _cache.set(cache_key, payload)
        return payload


async def _resolve_address_id(ctx: Context | None) -> str | None:
    """Find a delivery addressId, because search results depend on one.

    This is the field that made search look broken. Megamarket answers a body
    with ``addressId: None`` using HTTP 200, ``listingSize`` counting the
    products it found, and an **empty** ``items`` array — because every offer
    carries its own deliveryPossibilities and none of them can be delivered to
    nowhere. Confirmed against the maintained xob0t/mmparser, which resolves an
    address three different ways before it ever searches.

    Two sources, in order of trust:

    1. the logged-in profile's default address — exactly what the operator sees
       on the site, so prices and availability match their own experience. This
       reads a PRIVATE, account-gated endpoint (/profileService/address/list),
       so it happens only when the operator explicitly opted in via
       MEGAMARKET_USE_PROFILE_ADDRESS (default off). Off, the connector never
       touches the profile;
    2. the configured city (MEGAMARKET_ADDRESS, Moscow by default) through the
       public suggest endpoint, which works without a session.

    The winning source is recorded in the module-level ``_address_source``
    ("profile" | "suggest" | "none") and logged through ``megamarket.address``.
    _address_warnings() discloses it in _meta warnings only for the states that
    deserve attention (the opted-in profile read, or nothing resolved). The raw
    addressId itself never leaves the process.

    A failure here is not fatal: the caller still gets a search, and the empty
    result is reported honestly rather than as a mysterious zero.
    """
    global _address_id, _address_resolved, _address_source
    cache_key = _address_cache_key()
    cached = _address_cache.get(cache_key)
    if cached is not None:
        _address_id, _address_source = cached
        _address_resolved = True
        return _address_id

    _address_resolved = True
    if _USE_PROFILE_ADDRESS:
        try:
            profile = await _post("/profileService/address/list", {}, ctx, "address list")
            addresses = profile.get("profileAddresses")
            if isinstance(addresses, list) and addresses:
                preferred = next(
                    (a for a in addresses if isinstance(a, dict) and a.get("isDefault") is True),
                    next((a for a in addresses if isinstance(a, dict)), None),
                )
                if preferred and preferred.get("addressId"):
                    _address_id = str(preferred["addressId"])
                    _address_source = "profile"
                    _address_cache[cache_key] = (_address_id, _address_source)
                    log_event("megamarket.address", source="profile", region=str(preferred.get("region") or "")[:40])
                    return _address_id
        except Exception as exc:
            # Ordinary profile failures fall through; browser refusals and
            # human checks stop the call (R-MEGAMARKET-ONE-LOAD).
            _raise_if_host_pause(exc)
            log_event("megamarket.address_profile_failed", error=_redact(str(exc))[:120])
    else:
        log_event(
            "megamarket.address_profile_skipped",
            reason="MEGAMARKET_USE_PROFILE_ADDRESS is off; the profile endpoint is not read",
        )

    try:
        suggested = await _post(
            "/addressSuggestService/address/suggest",
            {"count": 10, "isSkipRegionFilter": True, "query": _ADDRESS},
            ctx,
            "address suggest",
        )
        items = suggested.get("items")
        if isinstance(items, list) and items and isinstance(items[0], dict):
            candidate = items[0].get("addressId")
            if candidate:
                _address_id = str(candidate)
                _address_source = "suggest"
                _address_cache[cache_key] = (_address_id, _address_source)
                log_event("megamarket.address", source="suggest", query=_ADDRESS[:40])
                return _address_id
    except Exception as exc:
        # R-CDP-HOST-PAUSE: a swallowed pause would cache a "none" address for
        # the process lifetime, so the search stays degraded after the cooldown.
        _raise_if_host_pause(exc)
        log_event("megamarket.address_suggest_failed", error=_redact(str(exc))[:120])

    _address_source = "none"
    _address_cache[cache_key] = (None, _address_source)
    log_event("megamarket.address_unresolved", configured=_ADDRESS[:40])
    return None


# url/parse returns filter bounds as words; the search endpoint wants the codes.
_FILTER_TYPE_CODES = {"EXACT_VALUE": 0, "LEFT_BOUND": 1, "RIGHT_BOUND": 2}


def _address_warnings() -> list[str]:
    """Disclose the address provenance only when it changes what the prices mean.

    A warning flips ``_meta.healthy`` to false (attach_meta: an empty warnings
    list is the healthy case), so this list is reserved for the two states an
    agent should act on before quoting a price: the opted-in profile read —
    a private account endpoint was used and the prices are personalized — and
    ``none``, where offers are priced for no address at all. The default
    suggest path is the normal healthy case: no warning, ``_meta.healthy``
    stays true, and the source remains observable through the
    ``megamarket.address`` log event and the documented behavior.
    """
    source = _address_source
    if source == "profile":
        return [
            "address_source:profile — prices and availability are personalized to the "
            "operator's default profile address",
            "profile_address_read: opted in via MEGAMARKET_USE_PROFILE_ADDRESS; the private "
            "account endpoint /profileService/address/list was read to resolve the default address",
        ]
    if source == "none":
        return [
            "address_source:none — no delivery address could be resolved, so offers are priced for no address at all"
        ]
    return []


# Resolved search params are cached per query for the process lifetime. Each
# resolution costs a browser navigation plus an API call, and an agent asks the
# same question repeatedly.
_search_params_cache: dict[str, dict[str, Any]] = {}


async def _navigate_catalog(page: PageLike, catalog_url: str) -> str:
    """Fallback navigation on the owned Playwright or raw-CDP tab, never a new tab."""
    _check_final_host(catalog_url, ALLOWED_HOSTS)
    await _polite_wait()
    raw_goto = getattr(page, "goto_and_status", None)
    if raw_goto is not None:
        status = await raw_goto(catalog_url)
        retry_after = None  # Raw-CDP navigation exposes status, not response headers.
        _check_browser_response(status, page.url)
        await asyncio.sleep(4)
    else:
        playwright_page: Any = page
        response = await playwright_page.goto(catalog_url, wait_until="domcontentloaded", timeout=20000)
        status = response.status if response is not None else None
        retry_after = response.headers.get("retry-after") if response is not None else None
        _check_browser_response(status, page.url, retry_after)
        await playwright_page.wait_for_timeout(4000)
    _check_browser_response(status, page.url, retry_after)
    if status in (407, 500, 502, 503, 504):
        raise NavBlocked(status, page.url)
    return page.url


async def _final_catalog_url(catalog_url: str, ctx: Context | None) -> str:
    """Fetch the redirect first; only a hidden redirect navigates the same tab.

    Ordinary probe failures keep the original URL. Refusals, human checks and
    escaped host policies terminate the search instead of weakening it.
    """
    try:
        async with _browser_session():
            page = await _session_page()
            await _polite_wait()
            raw = await asyncio.wait_for(
                page.evaluate(
                    """async (args) => {
                const res = await fetch(args.url, {credentials: 'include'});
                const metadata = {status: res.status, url: res.url,
                    retry_after: res.headers.get('Retry-After')};
                if (res.body) await res.body.cancel();
                return metadata;
            }""",
                    {"url": catalog_url},
                ),
                timeout=max(0.01, float(TIMEOUT)),
            )
            result = json.loads(raw) if isinstance(raw, str) else raw
            final_url = result.get("url") or catalog_url
            if final_url == "about:blank":
                _check_browser_response(result["status"], retry_after=result.get("retry_after"))
                return catalog_url
            _check_browser_response(result["status"], final_url, result.get("retry_after"))
            if result["status"] != 200:
                return catalog_url
            if final_url == catalog_url:
                final_url = await asyncio.wait_for(
                    _navigate_catalog(page, catalog_url), timeout=max(0.01, float(TIMEOUT))
                )
    except NavBlocked as exc:
        _check_browser_response(exc.status, exc.final_url)
        return catalog_url
    except Exception as exc:
        _raise_if_host_pause(exc)
        log_event("megamarket.redirect_failed", error=_redact(str(exc))[:120])
        return catalog_url
    if final_url and final_url not in (catalog_url, "about:blank"):
        log_event("megamarket.redirect", to=final_url[:120])
        return final_url
    return catalog_url


async def _resolve_search_params(query: str, ctx: Context | None) -> dict[str, Any]:
    """Ask Megamarket how to read its own search URL, then search with that.

    This is the step that was missing, and it is why a hand-built body came back
    with listingSize counting products and items empty. A text query is not just
    a string to Megamarket: url/parse maps it to an assumed collection, and the
    search endpoint wants that collection in `collectionId` and
    `selectedAssumedCollectionId`. Without them the listing has nothing to list.

    The maintained xob0t/mmparser never constructs a search body from a query
    either — it POSTs the catalog URL to urlService/url/parse first and feeds the
    returned params into the search. We do the same.

    Returns the fields to merge into the body, or an empty dict if url/parse is
    unavailable — in which case the caller still searches, just without the
    collection hints.
    """
    cached = _search_params_cache.get(query.strip())
    if cached is not None:
        return cached

    catalog_url = await _final_catalog_url(f"{SITE_BASE}/catalog/?q={urllib.parse.quote(query.strip())}", ctx)
    try:
        parsed = await _post("/urlService/url/parse", {"url": catalog_url}, ctx, "url parse")
    except Exception as exc:
        # R-MEGAMARKET-ONE-LOAD: a refused url/parse must end the search.
        _raise_if_host_pause(exc)
        log_event("megamarket.url_parse_failed", error=_redact(str(exc))[:120])
        return {}

    params = parsed.get("params")
    if not isinstance(params, dict):
        return {}

    collection = params.get("collection")
    if not isinstance(collection, dict):
        # A menu node carries the collection one level down.
        menu_node = params.get("menuNode")
        collection = menu_node.get("collection") if isinstance(menu_node, dict) else None
    collection_id = collection.get("collectionId") if isinstance(collection, dict) else None

    merchant = params.get("merchant")
    merchant_id = merchant.get("id") if isinstance(merchant, dict) else None

    filters = params.get("selectedListingFilters")
    converted: list[Any] = []
    if isinstance(filters, list):
        for entry in filters:
            if not isinstance(entry, dict):
                continue
            item = dict(entry)
            code = _FILTER_TYPE_CODES.get(str(item.get("type")))
            if code is not None:
                item["type"] = code
            converted.append(item)

    resolved: dict[str, Any] = {
        "searchText": params.get("searchText") or query.strip(),
        "collectionId": collection_id,
        "selectedAssumedCollectionId": collection_id,
        "merchant": {"id": merchant_id} if merchant_id else None,
        "selectedFilters": converted,
        "isMultiCategorySearch": bool(params.get("isMultiCategorySearch", False)),
    }
    log_event(
        "megamarket.search_params",
        collection=str(collection_id or "")[:40],
        multi=resolved["isMultiCategorySearch"],
    )
    _search_params_cache[query.strip()] = resolved
    return resolved


def _search_body(
    query: str, page: int, address_id: str | None = None, resolved: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Build the search request the mobile API actually accepts.

    Every field here is load-bearing. The connector used to post
    ``{"text": ..., "page": 1}``, which the API accepts with HTTP 200 and
    answers with an empty ``items`` array — indistinguishable from "nothing
    matched" unless you know the real schema. The search term is ``searchText``,
    paging is ``limit``/``offset`` rather than a page number, and
    ``requestVersion`` selects the response shape.

    ``addressId`` carries the resolved delivery address when one was resolved
    (profile default when opted in, otherwise the public suggest result for
    MEGAMARKET_ADDRESS). Without any address Megamarket answers listingSize>0
    with an empty items array — see _resolve_address_id — so _address_warnings
    flags in the response's _meta warnings the states that change what the
    prices mean (the profile read, or nothing resolved at all).
    """
    page = max(1, int(page))
    body: dict[str, Any] = {
        "requestVersion": _REQUEST_VERSION,
        "limit": _PAGE_SIZE,
        "offset": (page - 1) * _PAGE_SIZE,
        "isMultiCategorySearch": False,
        "searchByOriginalQuery": False,
        "selectedSuggestParams": [],
        "expandedFiltersIds": [],
        "sorting": 0,
        "ageMore18": None,
        "addressId": address_id,
        "showNotAvailable": True,
        "selectedFilters": [],
        "collectionId": None,
        "searchText": query.strip(),
        "selectedAssumedCollectionId": None,
        "merchant": None,
    }
    # url/parse knows which collection a query maps to; the plain body does not.
    if resolved:
        body.update({k: v for k, v in resolved.items() if v is not None or k in ("merchant", "collectionId")})
    return body


def _scoped(item: dict[str, Any], key: str) -> dict[str, Any]:
    """One nested object out of a search item, or an empty dict."""
    value = item.get(key)
    return value if isinstance(value, dict) else {}


def _parse_items(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], int | None, bool]:
    """Parse the goods array out of a search payload.

    A search item is not flat. The real shape nests the product under ``goods``
    and its price under ``favoriteOffer``::

        {"goods": {"goodsId": "100012345_678", "title": …, "webUrl": …},
         "favoriteOffer": {"finalPrice": 32990, "merchantName": …},
         "isAvailable": true, "offerCount": 3}

    Flat aliases are tried afterwards, so a payload that ever flattens keeps
    parsing. ``goodsId`` carries a merchant suffix after an underscore and the
    card endpoint wants the bare id, so it is split off here.

    The third return value says whether an items *container* was found at all.
    That distinction is the whole point: an empty list under a known key means
    the query matched nothing, while no known key holding a list means
    Megamarket moved the shape under us. Collapsing both into "zero items"
    is how a parser breaks silently and still reports success.
    """
    candidates = (
        payload.get("items"),
        payload.get("goods"),
        payload.get("products"),
        payload.get("data", {}).get("items") if isinstance(payload.get("data"), dict) else None,
    )
    container = next((c for c in candidates if isinstance(c, list)), None)
    items_raw = container if container is not None else []
    total = R.coerce_int(R.first_present(payload, "total", "totalCount", "count"))
    out: list[dict[str, Any]] = []
    for it in items_raw:
        if not isinstance(it, dict):
            continue
        goods = _scoped(it, "goods")
        offer = _scoped(it, "favoriteOffer")

        def pick(*aliases: str, _g: dict[str, Any] = goods, _o: dict[str, Any] = offer, _i: dict[str, Any] = it) -> Any:
            for scope in (_g, _o, _i):
                value = R.first_present(scope, *aliases)
                if value is not None:
                    return value
            return None

        raw_id = pick("goodsId", "id", "goods_id", "itemId")
        price = R.coerce_price(pick("finalPrice", "price", "currentPrice"))
        old_price = R.coerce_price(pick("oldPrice", "basePrice", "strikePrice"))
        available = it.get("isAvailable")
        out.append(
            {
                "item_id": str(raw_id).split("_")[0] if raw_id is not None else None,
                "title": pick("title", "name", "goodsName"),
                "price_rub": price,
                "old_price_rub": old_price,
                "rating": R.coerce_rating(pick("rating", "ratingScore")),
                "rating_count": R.coerce_int(pick("reviewCount", "reviewsCount", "ratingCount")),
                "url": page_link(pick("webUrl", "url", "link"), SITE_BASE, ALLOWED_HOSTS) or None,
                "image_url": goods.get("titleImage") if isinstance(goods.get("titleImage"), str) else "",
                "is_available": available if isinstance(available, bool) else None,
            }
        )
    return out, total, container is not None


@mcp.tool(
    name="megamarket_search",
    annotations=ToolAnnotations(
        title="Megamarket Search",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def megamarket_search(
    query: Annotated[str, Field(min_length=1, max_length=200, description="Search text, e.g. 'стиральная машина'")],
    ctx: Context | None = None,
) -> MegamarketSearchResponse:
    """Search the Megamarket catalog via the mobile API, inside the operator's Chrome.

    Prices and availability depend on the delivery address: by default a public
    city-level one (MEGAMARKET_ADDRESS); only with MEGAMARKET_USE_PROFILE_ADDRESS=1
    does the logged-in profile's default address win — that reads a private
    account endpoint, and the response says so in _meta.warnings
    ("address_source:profile" plus a "profile_address_read" notice).
    Any warning that is not prefixed "info:" makes _meta.healthy false — the
    address warnings above, empty_result, no_prices_on_page and shape drift; the
    default suggest path answers healthy with no address warning.

    price_rub is None when the tile states no price — never 0.

    Full field list and error codes: `guide://megamarket/megamarket_search`.
    """
    log_event("megamarket_search.start", query=query[:60])
    try:
        async with _browser_session():
            address_id = await _resolve_address_id(ctx)
            resolved = await _resolve_search_params(query, ctx)
            body = _search_body(query, 1, address_id, resolved)
            payload = await _post(
                "/catalogService/catalog/search",
                body,
                ctx,
                "search",
            )
        items_raw, total, container_found = _parse_items(payload)
        listing_size = R.coerce_int(payload.get("listingSize"))
        items = [MegamarketSearchItemOut(**it) for it in items_raw]
        warnings: list[str] = _address_warnings()
        # A 200 that parses to nothing is the dangerous case: without these two
        # guards the tool reports success with zero offers, and compare_prices
        # then calls the comparison complete while Megamarket has silently
        # contributed nothing at all.
        if not container_found:
            raise_tool_error(
                ParserDriftError(
                    "search payload carried no items array under items/goods/products/data.items — "
                    "the response shape moved; verify manually before trusting Megamarket results"
                )
            )
        if not items and total not in (0, None):
            raise_tool_error(
                ParserDriftError(
                    f"search reported total={total} but no parseable items — item shape moved; verify manually"
                )
            )
        if not items and listing_size:
            # listingSize counts what the catalog matched, so a positive count
            # with an empty items array is not "nothing found" — the products
            # exist and no *offer* came back. That happens when the request
            # carries no delivery address: every offer has its own
            # deliveryPossibilities, and none can be delivered to nowhere.
            # The message names the address *source*, never the raw addressId —
            # the same privacy boundary the success-path serialization keeps.
            raise_tool_error(
                TransportDownError(
                    f"Megamarket matched {listing_size} products but returned no offers"
                    + (f" (collection {resolved.get('collectionId')})" if resolved.get("collectionId") else "")
                    + (
                        " and no delivery address could be resolved. Set MEGAMARKET_ADDRESS to a city, "
                        "or set MEGAMARKET_USE_PROFILE_ADDRESS=1 so the logged-in profile's default "
                        "address is used."
                        if not address_id
                        else " for the resolved delivery address (address_source:"
                        + (_address_source or "unknown")
                        + "). The address may not be deliverable for this query; "
                        "try another city via MEGAMARKET_ADDRESS."
                    )
                )
            )
        if not items:
            # An empty array under a known key with listingSize 0 or absent is a
            # legitimate zero-result answer, so this stays a success.
            warnings.append(
                "empty_result: no items for this query. Megamarket also answers an unauthenticated or "
                "addressless session with an empty result rather than an error, so check the session "
                "before concluding the product does not exist"
            )
        else:
            # The selfcheck compares this payload against the captured family
            # registry; the tool's own answer now carries the same drift
            # signal, so an agent does not need a human running doctor to
            # learn the shape moved. The parsed items emit every key
            # unconditionally, so the guard runs on the RAW envelope the
            # parser binds through; the empty-result warning above already
            # covers a vacuously empty payload.
            drift = R.shape_drift_warning(payload, SEARCH_REQUIRED_FAMILIES, source="megamarket_search")
            if drift:
                warnings.append(drift)
            # Every price alias (finalPrice/price/currentPrice) dying at once
            # returns a full page of priceless items, which used to answer
            # _meta.healthy=true — the WB/Ozon/Taobao/Yandex guard this
            # connector was missing.
            warnings.extend(
                R.validate_items(
                    [it.model_dump() for it in items], require_title=True, absent_price="no_prices_on_page"
                )
            )
        result = MegamarketSearchResponse(
            query=query, tier_used="cdp", count=len(items), total_count=total, items=items
        )
        attached = R.attach_meta(
            result.model_dump(by_alias=True, exclude={"meta"}), warnings, source="megamarket_search"
        )
        result.meta = MetaOut(**attached["_meta"])
        if result.meta.healthy:
            _store_validated("/catalogService/catalog/search", body, payload)
        return result
    except ToolError:
        raise
    except Exception as exc:
        log_event("megamarket_search.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"megamarket_search failed: {exc}"))


@mcp.tool(
    name="megamarket_card",
    annotations=ToolAnnotations(
        title="Megamarket Product Card",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def megamarket_card(
    item_id_or_url: Annotated[
        str, Field(min_length=1, max_length=300, description="Goods id or megamarket.ru product URL")
    ],
    ctx: Context | None = None,
) -> MegamarketCardResponse:
    """Fetch one Megamarket product card.

    price_rub and old_price_rub are None when the card states none — never 0.

    Full field list and error codes: `guide://megamarket/megamarket_card`.
    """
    log_event("megamarket_card.start", input=item_id_or_url[:80])
    try:
        item_id = _extract_item_id(item_id_or_url)
        if item_id is None:
            raise_tool_error(BadRequestError(f"could not extract a goods id from {item_id_or_url!r}"))
        card_body = {"goodsId": item_id, "merchantId": "0"}
        payload = await _post(
            # productCardMainInfo/get is the endpoint the mobile app uses;
            # productCard/get was a guess and is not part of the API.
            "/catalogService/productCardMainInfo/get",
            card_body,
            ctx,
            "card",
        )
        card = payload.get("goods") if isinstance(payload.get("goods"), dict) else payload.get("data", payload)
        if not isinstance(card, dict) or not card:
            raise_tool_error(NotFoundError(f"Megamarket goods {item_id} returned an empty card."))
        result = MegamarketCardResponse(
            item_id=item_id,
            title=R.first_present(card, "title", "name", "goodsName"),
            price_rub=R.coerce_price(R.first_present(card, "price", "currentPrice", "finalPrice")),
            old_price_rub=R.coerce_price(R.first_present(card, "oldPrice", "basePrice")),
            is_available=R.first_present(card, "isAvailable", "available", "inStock"),
            rating=R.coerce_rating(R.first_present(card, "rating", "ratingScore")),
            rating_count=R.coerce_int(R.first_present(card, "reviewCount", "reviewsCount")),
            url=page_link(R.first_present(card, "url", "webUrl"), SITE_BASE, ALLOWED_HOSTS)
            or f"{SITE_BASE}/product/{item_id}",
            tier_used="cdp",
        )
        card_warnings: list[str] = []
        card_fields = result.model_dump(by_alias=True, exclude={"meta"})
        if result.price_rub is None and result.old_price_rub is None:
            # No price alias matched at all. The container parsed, so this is the
            # card's own value drift; without the warning the call answered
            # _meta.healthy=true with price_rub=null.
            card_warnings.append(
                "no_price: no price alias (price/currentPrice/finalPrice) matched on the card (value selector drift?)"
            )
        # The card reports stock as is_available, which validate_offer does not
        # know; map it so "available but unpriced" fires the same contradiction
        # the search connectors report.
        card_warnings.extend(R.validate_offer({**card_fields, "in_stock": card_fields.get("is_available")}))
        attached = R.attach_meta(card_fields, card_warnings, source="megamarket_card")
        result.meta = MetaOut(**attached["_meta"])
        if result.meta.healthy:
            _store_validated("/catalogService/productCardMainInfo/get", card_body, payload)
        return result
    except ToolError:
        raise
    except Exception as exc:
        log_event("megamarket_card.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"megamarket_card failed: {exc}"))


# CLI-only drift canary: ``marketplace-mcp doctor`` imports and calls megamarket_selfcheck()
# directly. It is deliberately NOT registered as an MCP tool — selfchecks are
# operator diagnostics, and their input/output schemas would be billed in every
# client request.
async def megamarket_selfcheck(ctx: Context | None = None) -> MegamarketSelfcheckResponse:
    """Structural drift canary for Megamarket (tri-state). Posts one live search
    through CDP and checks items parse.

    A ServicePipe code-7 refusal or CDP-down is ``inconclusive`` (transport),
    NEVER drift. Only a reached-200 catalog body that fails the parse smoke is
    ``drift``. From a machine whose Chrome has not passed the challenge,
    inconclusive is the expected verdict.

    ## Return Format

    MegamarketSelfcheckResponse: {status, healthy, connector, checks, ...}.

    ## Error Format

    Raises ToolError (TransportDownError) ONLY on an unexpected internal bug
    that prevents the canary from producing any verdict. Transport/block
    failures of individual sub-checks map to inconclusive entries, not errors.
    """
    log_event("megamarket_selfcheck.start")
    try:
        result = await _megamarket_selfcheck_impl(ctx)
        log_event("megamarket_selfcheck.done", status=result.status)
        return result
    except ToolError:
        raise
    except Exception as exc:
        log_event("megamarket_selfcheck.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"megamarket_selfcheck failed: {exc}"))


async def _megamarket_selfcheck_impl(ctx: Context | None) -> MegamarketSelfcheckResponse:
    checks: dict[str, dict] = {}
    baseline = "mobile-api-search-v1"
    try:
        async with asyncio.timeout(90), _browser_session():
            address_id = await _resolve_address_id(ctx)
            resolved = await _resolve_search_params("телефон", ctx)
            body = _search_body("телефон", 1, address_id, resolved)
            payload = await _post(
                "/catalogService/catalog/search",
                body,
                ctx,
                "selfcheck",
            )
    except ToolError as exc:
        checks["search"] = R.selfcheck_error_entry(exc, baseline=baseline, notes=[str(exc)[:160]])
    except Exception as exc:
        checks["search"] = R.selfcheck_error_entry(exc, baseline=baseline)
    else:
        items_raw, total, container_found = _parse_items(payload)
        if items_raw:
            # Items parsing is not enough: the parser binds the raw envelope
            # through alias families, and the loss of a whole family is drift
            # the count above cannot see. Same registry megamarket_search warns
            # with at runtime.
            missing = missing_required_families(R.shape_signature(payload))
            if missing:
                lost = "; ".join("/".join(family) for family in missing)
                checks["search"] = R.selfcheck_entry(
                    "drift",
                    baseline=baseline,
                    reason="shape_drift",
                    notes=[f"{len(items_raw)} items parsed, but parser-critical key families lost: {lost}"],
                )
            else:
                priced = [it for it in items_raw if it.get("price_rub") is not None]
                reason = R.price_gate(len(items_raw), len(priced))
                state = "drift" if reason else "healthy"
                checks["search"] = R.selfcheck_entry(
                    state, baseline=baseline, notes=[f"{len(items_raw)} items, {len(priced)} priced"], reason=reason
                )
        elif container_found and total not in (0, None):
            # total says there are matches and none of them parsed. That is a
            # contradiction inside one payload, so the item shape moved.
            checks["search"] = R.selfcheck_entry(
                "drift",
                baseline=baseline,
                reason="parse_smoke_failed",
                notes=[f"total={total} but no items parsed — the item shape moved"],
            )
        elif container_found:
            # The canary is a common term that always has matches, so an empty
            # array is not "nothing found". The parser is fine — it found the
            # container and read it — which rules out drift. What is left is
            # the session: since early 2025 Megamarket answers an unauthenticated
            # client with an empty result rather than an error, a behaviour the
            # public mmparser project documents and works around with cookies.
            # Calling this drift would send the operator to read parser code
            # that has nothing wrong with it.
            checks["search"] = R.selfcheck_entry(
                "inconclusive",
                baseline=baseline,
                reason="not_authenticated",
                notes=[
                    "ServicePipe passed and the envelope parsed, but items is empty for a canary query — "
                    "the scraping-profile Chrome is most likely not logged in to Megamarket"
                ],
            )
        else:
            checks["search"] = R.selfcheck_entry(
                "drift",
                baseline=baseline,
                reason="parse_smoke_failed",
                notes=["no items container in the payload — the response shape moved"],
            )

    result_dict = R.selfcheck_result(
        "megamarket",
        checks,
        required=("search",),
        server_version=SERVER_VERSION,
        server_started_at=SERVER_STARTED_AT,
        process_id=None,
    )
    result = MegamarketSelfcheckResponse(**result_dict)
    # A repeated selfcheck stays one load (R-MEGAMARKET-ONE-LOAD), and the cache
    # holds only rows the search tool itself accepts.
    with suppress(ValidationError):
        if result.healthy and all(MegamarketSearchItemOut(**item) for item in items_raw):
            _store_validated("/catalogService/catalog/search", body, payload)
    return result


# Advertised output schemas are the dominant constant cost of an MCP mount:
# replace the full Pydantic tree with top-level field names (~64 % fewer
# wire tokens on the unified server).
apply_compact_output_schemas(mcp)

# The reference half of every tool description is served as an MCP resource
# (guide://<source>/<tool>) and the error taxonomy as marketplace://errors, so
# the agent pays for them when it reads them instead of on every request.
register_reference_resources(mcp)
