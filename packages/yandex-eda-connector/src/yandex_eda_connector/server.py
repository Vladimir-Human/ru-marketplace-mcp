"""Yandex Eda Retail (eda.yandex.ru) MCP connector.

Reads Moscow retail grocery stores on Yandex Eda (Перекрёсток, Пятёрочка,
Дикси, Лента, ВкусВилл, Магнит, Азбука вкуса, etc.) using two clean tiers
verified live 2026-12-04:
  - Tier-1 anonymous HTTPS JSON API for multi-store and single-store search:
    ``POST https://eda.yandex.ru/eats/v1/full-text-search/v1/search`` (``selector="shop"``)
    and ``POST https://eda.yandex.ru/api/v1/menu/search``.
  - Tier-2 read-only Chrome CDP same-origin ``fetch()`` via ``mcp_core.kit.render_json``
    for product detail cards (``POST /api/v2/menu/product``), because plain
    anonymous HTTP to ``/api/v2/menu/product`` answers HTTP 403 ``x-yandex-captcha: 403``.

Location & privacy: uses only public central Moscow coordinates (``55.7602, 37.6085``,
configurable via ``YANDEX_EDA_LAT`` / ``YANDEX_EDA_LON``); never uses personal
addresses, Yandex ID login, or account cookies.

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC.
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose read-only Yandex Eda Retail grocery search (Tier-1 HTTPS), product cards (Tier-2 CDP fetch) and CLI selfcheck.
# SCOPE: Paced bounded HTTPS + CDP JSON reads, host cooldowns, SmartCaptcha classification, validated caching, FastMCP wiring.
# DEPENDS: FastMCP; httpx; mcp_core grocery_location/cache/errors/http/kit/logging/output_schema/pacing/redact/resilience/resources/transport; parser; models_output; settings; shape_reference.
# LINKS: M-YANDEX-EDA; M-YANDEX-EDA-PARSER; M-HTTP-TIER; M-KIT; M-PACING; M-RESILIENCE; R-YANDEX-EDA-CONNECTOR; R-NO-FABRICATION; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; R-NO-PERSONAL-DATA; R-GROCERY-LOCATION.routing; R-GROCERY-LOCATION.privacy.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _polite_wait: Enforce Yandex Eda live pacing floor via mcp_core.kit.polite_wait.
# _check_cooldown: Fast-fail when eda.yandex.ru has an active host cooldown.
# _post_json: Execute one paced, capped, retry-bounded HTTPS POST with SmartCaptcha/429/cooldown handling.
# _cdp_fetch_card: Run same-origin /api/v2/menu/product fetch via mcp_core.kit.render_json with SmartCaptcha/429/cap checks.
# yandex_eda_search: Read the request-local search point and scope the in-memory cache to its exact value.
# Cache admission: Evict malformed cache hits, never the last valid response on a failed refresh.
# yandex_eda_card: Public MCP tool for one retail store product card with strict ID/store verification and nutrition.
# yandex_eda_selfcheck: Uncached tri-state CLI canary chaining Tier-1 search into card check and gated on R.price_gate.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import uuid
from typing import Annotated, Any

import httpx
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
from mcp_core.grocery_location import current_location
from mcp_core.http import parse_retry_after
from mcp_core.kit import polite_wait, render_json
from mcp_core.logging import log_event
from mcp_core.output_schema import apply_compact_output_schemas
from mcp_core.pacing import Pacer, host_cooldowns
from mcp_core.redact import redact_error_text as _redact
from mcp_core.resources import register_reference_resources
from mcp_core.transport import (
    DEFAULT_USER_AGENT,
    RETRYABLE_STATUSES,
    BodyTooLargeError,
    build_client,
    proxy_from_env,
    read_capped_text,
)
from mcp_core.transport.chrome_cdp import NavBlocked
from pydantic import Field

from yandex_eda_connector import parser
from yandex_eda_connector.models_output import (
    MetaOut,
    YandexEdaCardResponse,
    YandexEdaSearchResponse,
    YandexEdaSelfcheckResponse,
)
from yandex_eda_connector.settings import DEFAULT_MOSCOW_LAT, DEFAULT_MOSCOW_LON, get_settings
from yandex_eda_connector.shape_reference import (
    CARD_REQUIRED_KEYS,
    CARD_SHAPE_REFERENCE,
    SEARCH_REQUIRED_KEYS,
    SEARCH_SHAPE_REFERENCE,
)

# START_BLOCK_RUNTIME_STATE
_settings = get_settings()

SERVER_VERSION = "3.1.2"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

ALLOWED_HOSTS = parser.ALLOWED_HOSTS
SITE_BASE = parser.SITE_BASE
API_HOST = parser.API_HOST
FTS_SEARCH_URL = f"{SITE_BASE}/eats/v1/full-text-search/v1/search"
PLACE_SEARCH_URL = f"{SITE_BASE}/api/v1/menu/search"
RETAIL_NAV_URL = parser.RETAIL_NAV_URL

# Anonymous per-process random device token (zero personal identity or account credentials).
_ANON_DEVICE_ID = uuid.uuid4().hex

_min_gap = _settings.min_gap
_pacer = Pacer(_min_gap)
_cache: TTLCache[Any] = TTLCache(ttl_s=_settings.cache_ttl, max_entries=256)
_cdp_lock = asyncio.Lock()

mcp = FastMCP(
    name="yandex-eda-connector",
    version=SERVER_VERSION,
    instructions=(
        "Yandex Eda Retail (eda.yandex.ru) multi-store grocery catalog covering Moscow supermarkets "
        "(Перекрёсток, Пятёрочка, Дикси, Лента, ВкусВилл, Магнит, Азбука вкуса, etc., configurable via "
        "YANDEX_EDA_LAT/YANDEX_EDA_LON). yandex_eda_search runs over anonymous Tier-1 HTTPS; "
        "yandex_eda_card reads /api/v2/menu/product inside the operator's Chrome over CDP. "
        "Missing or out-of-stock prices are None, never 0. Every tool's full field list and error codes "
        "are MCP resources (`guide://<source>/<tool>`); all error codes together are `marketplace://errors`."
    ),
)
# END_BLOCK_RUNTIME_STATE


# START_BLOCK_TRANSPORT_AND_GUARDS
def _proxy() -> str | None:
    return (_settings.proxy.get_secret_value() or "").strip() or proxy_from_env("YANDEX_EDA_PROXY")


async def _polite_wait() -> None:
    """Space Yandex Eda requests via _min_gap (module-level test seam)."""
    await polite_wait(_pacer, _min_gap)


def _check_cooldown() -> None:
    """Fast-fail when eda.yandex.ru has an active rate-limit cooldown."""
    entry = host_cooldowns().active(API_HOST)
    if entry is not None:
        raise_tool_error(RateLimitedError("yandex_eda", retry_after_s=entry.remaining_s))


def _record_429(retry_after_raw: str | None) -> float:
    delay = parse_retry_after(retry_after_raw)
    cooldown_s = delay if (delay is not None and delay > 0) else 30.0
    host_cooldowns().record(API_HOST, cooldown_s, reason="rate_limited", status_code=429)
    _pacer.record_refusal()
    return cooldown_s


async def _post_json(url: str, label: str, body: dict[str, Any]) -> Any:
    """Execute one paced, capped, retry-bounded HTTPS POST to eda.yandex.ru."""
    log_event(f"{label}: POST {url}", level=logging.DEBUG, logger_name=__name__)
    # The two search APIs spell the fields differently. Always use the exact point in this request.
    position = body["location"]
    lat = position["latitude"] if "latitude" in position else position["lat"]
    lon = position["longitude"] if "longitude" in position else position["lon"]
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "ru-RU,ru;q=0.9",
        "Content-Type": "application/json",
        "Origin": SITE_BASE,
        "Referer": RETAIL_NAV_URL,
        "X-App-Version": "17.0.0",
        "X-Platform": "eda_desktop_web",
        "X-Device-Id": _ANON_DEVICE_ID,
        "X-Ya-Coordinates": f"latitude={lat},longitude={lon}",
    }
    retries = _settings.net_retries
    backoff_s = _settings.net_backoff_s
    max_bytes = _settings.max_body_bytes
    client = build_client(timeout_s=_settings.timeout, headers=headers, proxy=_proxy())
    status = 0
    resp_headers: dict[str, str] = {}
    text = ""
    async with client:
        for attempt in range(retries + 1):
            _check_cooldown()
            await _polite_wait()
            try:
                req = client.build_request("POST", url, json=body)
                resp = await client.send(req, stream=True)
                try:
                    cap = min(max_bytes, 64_000) if resp.status_code >= 400 else max_bytes
                    text = await read_capped_text(resp, cap)
                    status = resp.status_code
                    resp_headers = dict(resp.headers)
                finally:
                    await resp.aclose()
            except BodyTooLargeError as exc:
                raise_tool_error(TransportDownError(f"{label}: {exc}", provider="yandex_eda"))
            except httpx.TimeoutException as exc:
                if attempt < retries:
                    await asyncio.sleep(backoff_s * (2**attempt))
                    continue
                raise_tool_error(UpstreamTimeoutError(f"{label}: {type(exc).__name__}", provider="yandex_eda"))
            except httpx.TransportError as exc:
                if attempt < retries:
                    await asyncio.sleep(backoff_s * (2**attempt))
                    continue
                raise_tool_error(TransportDownError(f"{label}: {type(exc).__name__}", provider="yandex_eda"))

            if status in RETRYABLE_STATUSES and attempt < retries:
                await asyncio.sleep(backoff_s * (2**attempt))
                continue
            break

    if status == 429:
        ra = resp_headers.get("retry-after") or resp_headers.get("Retry-After")
        cooldown_s = _record_429(ra)
        raise_tool_error(RateLimitedError("yandex_eda", retry_after_s=cooldown_s))
    if sc_reason := parser.detect_smartcaptcha(status, resp_headers, text, url=url):
        _pacer.record_refusal()
        raise_tool_error(
            ChallengeRequiredError(
                f"Yandex Eda requested SmartCaptcha verification ({sc_reason}).",
                provider="yandex_eda",
                challenge_type="smartcaptcha",
            )
        )
    if status == 404:
        raise_tool_error(NotFoundError(f"{label}: resource not found upstream", provider="yandex_eda"))
    if status != 200:
        # A rejection may echo the entire request, including the destination. Keep the status, not the body.
        raise_tool_error(
            TransportDownError(f"{label}: upstream HTTP {status}", provider="yandex_eda", status_code=status)
        )
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise_tool_error(ParserDriftError(f"{label}: response was not valid JSON ({exc})", provider="yandex_eda"))
    _pacer.record_success()
    host_cooldowns().clear(API_HOST)
    return data


async def _cdp_render(url: str, extract_js: str, wait_ms: int, ctx: Context | None) -> dict[str, Any]:
    """Open ``url`` in the operator's Chrome over CDP and run ``extract_js`` via render_json."""
    _ = ctx
    return await render_json(
        url,
        extract_js,
        wait_ms,
        lock=_cdp_lock,
        allowed_hosts=ALLOWED_HOSTS,
        wait=_polite_wait,
        max_body_bytes=_settings.max_body_bytes,
        evaluate_timeout=_settings.timeout,
        wait_for_dom_parsed=True,
    )


async def _cdp_fetch_card(place_slug: str, product_public_id: str, ctx: Context | None) -> dict[str, Any]:
    """Fetch /api/v2/menu/product inside a validated eda.yandex.ru tab via Chrome CDP."""
    _check_cooldown()
    lat, lon = current_location().search_point(
        configured=(_settings.lat, _settings.lon), moscow=(DEFAULT_MOSCOW_LAT, DEFAULT_MOSCOW_LON)
    )
    extract_js = parser.build_card_fetch_js(
        place_slug,
        product_public_id,
        lat=lat,
        lon=lon,
        max_body_bytes=_settings.max_body_bytes,
        timeout_ms=int(min(_settings.timeout * 1000, 20_000)),
    )
    try:
        envelope = await _cdp_render(RETAIL_NAV_URL, extract_js, wait_ms=4000, ctx=ctx)
    except TimeoutError:
        raise_tool_error(
            UpstreamTimeoutError(
                "yandex_eda_card: Chrome CDP render timed out",
                provider="yandex_eda",
            )
        )
    except NavBlocked as exc:
        if exc.status == 429:
            cooldown_s = _record_429(None)
            raise_tool_error(RateLimitedError("yandex_eda", retry_after_s=cooldown_s))
        nav_status = int(exc.status) if exc.status is not None else 0
        nav_url = str(getattr(exc, "final_url", "") or "")
        if sc_reason := parser.detect_smartcaptcha(nav_status, None, "", url=nav_url):
            _pacer.record_refusal()
            raise_tool_error(
                ChallengeRequiredError(
                    f"Yandex Eda navigation hit SmartCaptcha ({sc_reason}).",
                    provider="yandex_eda",
                    challenge_type="smartcaptcha",
                )
            )
        _pacer.record_refusal()
        raise_tool_error(
            TransportDownError(
                f"yandex_eda_card: Chrome CDP navigation blocked (HTTP {exc.status}).",
                provider="yandex_eda",
                status_code=exc.status,
            )
        )

    if not isinstance(envelope, dict):
        raise_tool_error(
            ParserDriftError(
                "yandex_eda_card: Chrome CDP extractor did not return a JSON object", provider="yandex_eda"
            )
        )
    if envelope.get("smartcaptcha") is True:
        _pacer.record_refusal()
        raise_tool_error(
            ChallengeRequiredError(
                f"Yandex Eda requested SmartCaptcha verification ({envelope.get('reason') or 'page wall'}).",
                provider="yandex_eda",
                challenge_type="smartcaptcha",
            )
        )
    if envelope.get("oversized") is True:
        raise_tool_error(
            TransportDownError(
                f"yandex_eda_card: /api/v2/menu/product exceeded body cap ({envelope.get('bytes')} bytes)",
                provider="yandex_eda",
            )
        )
    if envelope.get("fetch_error"):
        fetch_err = _redact(str(envelope["fetch_error"]))[:160]
        lowered_err = fetch_err.lower()
        if "aborterror" in lowered_err or "aborted" in lowered_err or "timeout" in lowered_err:
            raise_tool_error(UpstreamTimeoutError("yandex_eda_card: in-page fetch timed out", provider="yandex_eda"))
        raise_tool_error(TransportDownError("yandex_eda_card: in-page fetch failed", provider="yandex_eda"))

    raw_status = envelope.get("status")
    if isinstance(raw_status, bool) or not isinstance(raw_status, int):
        raise_tool_error(
            ParserDriftError(
                f"yandex_eda_card: invalid HTTP status in CDP envelope ({raw_status!r})",
                provider="yandex_eda",
            )
        )
    status = raw_status
    text = str(envelope.get("text") or "")
    captcha_hdr = str(envelope.get("captcha_header") or "")
    retry_after = str(envelope.get("retry_after") or "") or None
    hdrs = {"x-yandex-captcha": captcha_hdr} if captcha_hdr else None

    if status == 429:
        cooldown_s = _record_429(retry_after)
        raise_tool_error(RateLimitedError("yandex_eda", retry_after_s=cooldown_s))
    if sc_reason := parser.detect_smartcaptcha(status, hdrs, text, url=str(envelope.get("page_url") or "")):
        _pacer.record_refusal()
        raise_tool_error(
            ChallengeRequiredError(
                f"Yandex Eda /api/v2/menu/product hit SmartCaptcha ({sc_reason}). Open https://eda.yandex.ru/moscow/retail "
                "in the scraping Chrome, pass the check, then retry.",
                provider="yandex_eda",
                challenge_type="smartcaptcha",
            )
        )
    if status == 404:
        raise_tool_error(
            NotFoundError(
                f"Yandex Eda product {product_public_id} was not found in store {place_slug}.",
                provider="yandex_eda",
            )
        )
    if status >= 500:
        raise_tool_error(
            TransportDownError(f"yandex_eda_card: upstream HTTP {status}", provider="yandex_eda", status_code=status)
        )
    if status != 200:
        raise_tool_error(
            TransportDownError(
                f"yandex_eda_card: upstream HTTP {status}",
                provider="yandex_eda",
                status_code=status,
            )
        )
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise_tool_error(
            ParserDriftError(f"yandex_eda_card: /api/v2/menu/product returned non-JSON ({exc})", provider="yandex_eda")
        )
    if not isinstance(payload, dict):
        raise_tool_error(ParserDriftError("yandex_eda_card: card payload is not a JSON object", provider="yandex_eda"))
    _pacer.record_success()
    host_cooldowns().clear(API_HOST)
    return payload


# END_BLOCK_TRANSPORT_AND_GUARDS


# START_BLOCK_MCP_TOOLS
@mcp.tool(
    name="yandex_eda_search",
    annotations=ToolAnnotations(
        title="Yandex Eda Retail Search",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def yandex_eda_search(
    query: Annotated[
        str,
        Field(min_length=1, max_length=200, description="Grocery search text, e.g. 'молоко' or 'яблоки'"),
    ],
    limit: Annotated[
        int,
        Field(default=20, ge=1, le=50, description="Maximum number of retail grocery items to return (1..50)."),
    ] = 20,
    place_slug: Annotated[
        str | None,
        Field(
            default=None,
            max_length=120,
            description="Optional retail store slug (e.g. 'perekryostok_dn3hm') to search inside one supermarket.",
        ),
    ] = None,
    ctx: Context | None = None,
) -> YandexEdaSearchResponse:
    """Search Moscow retail grocery stores on Yandex Eda (eda.yandex.ru) over anonymous HTTPS.

    Filters strictly to retail grocery shops (business='shop', excluding restaurants).
    price_rub is the everyday ruble price (None when absent, out of stock, or
    conditional-only — never 0). Weighted produce includes weight_data unit pricing
    (₽/кг) and quantum pack weights. Pass card_handle ('<place_slug>/<product_id>')
    into yandex_eda_card for ingredients and nutrition.

    Full field list and error codes: `guide://yandex/yandex_eda_search`.
    """
    _ = ctx
    log_event("yandex_eda_search.start", query=query[:60], limit=limit, single_store=bool(place_slug))
    try:
        cleaned = query.strip()
        if not cleaned:
            raise_tool_error(BadRequestError("query must contain non-whitespace characters"))
        validated_place: str | None = None
        if place_slug is not None and place_slug.strip():
            validated_place = parser.validate_place_slug(place_slug)
            if validated_place is None:
                raise_tool_error(BadRequestError("invalid place_slug: expected a retail store slug"))

        lat, lon = current_location().search_point(
            configured=(_settings.lat, _settings.lon), moscow=(DEFAULT_MOSCOW_LAT, DEFAULT_MOSCOW_LON)
        )
        cache_key = f"search:{cleaned.lower()}:{validated_place or '*'}:{limit}:{lat}:{lon}"
        cached = _cache.get(cache_key)
        if cached is not None:
            payload, tier = cached, "cache"
        else:
            if validated_place:
                payload = await _post_json(
                    PLACE_SEARCH_URL,
                    "yandex_eda_search",
                    {
                        "place_slug": validated_place,
                        "text": cleaned,
                        "location": {"lat": lat, "lon": lon},
                    },
                )
            else:
                payload = await _post_json(
                    FTS_SEARCH_URL,
                    "yandex_eda_search",
                    {
                        "text": cleaned,
                        "location": {"latitude": lat, "longitude": lon},
                        "selector": "shop",
                    },
                )
            tier = "http_json"

        try:
            if validated_place:
                items, warnings, is_empty = parser.parse_place_search_response(
                    payload, place_slug=validated_place, limit=limit
                )
                stores_count = 1 if items else 0
            else:
                items, stores_count, warnings, is_empty = parser.parse_fts_search_response(payload, limit=limit)
        except ValueError as exc:
            if tier == "cache":
                _cache.invalidate(cache_key)
            raise_tool_error(ParserDriftError(f"yandex_eda_search: {exc}", provider="yandex_eda"))

        if is_empty:
            result = YandexEdaSearchResponse(
                query=cleaned,
                place_slug=validated_place,
                tier_used=tier,
                stores_count=0,
                count=0,
                items=[],
            )
            attached = R.attach_meta(
                result.model_dump(by_alias=True, exclude={"meta"}),
                R.bound_warnings(["info:no_results: Yandex Eda retail reported zero matches for this query"]),
                source="yandex_eda_search",
            )
            result.meta = MetaOut(**attached["_meta"])
            if tier == "http_json" and result.meta.healthy:
                _cache.set(cache_key, payload)
            return result

        if not validated_place:
            drift = R.shape_drift_warning(payload, SEARCH_REQUIRED_KEYS, source="yandex_eda_search")
            if drift:
                warnings.append(drift)

        result = YandexEdaSearchResponse(
            query=cleaned,
            place_slug=validated_place,
            tier_used=tier,
            stores_count=stores_count,
            count=len(items),
            items=items,
        )
        attached = R.attach_meta(
            result.model_dump(by_alias=True, exclude={"meta"}),
            R.bound_warnings(warnings),
            source="yandex_eda_search",
        )
        result.meta = MetaOut(**attached["_meta"])
        if tier == "http_json" and result.meta.healthy:
            _cache.set(cache_key, payload)
        return result
    except ToolError:
        raise
    except Exception as exc:
        # A transport exception may include the location-bearing request body. Keep the exception class only.
        log_event("yandex_eda_search.error", exc_type=type(exc).__name__)
        raise_tool_error_from(exc, f"yandex_eda_search failed: {type(exc).__name__}", provider="yandex_eda")


@mcp.tool(
    name="yandex_eda_card",
    annotations=ToolAnnotations(
        title="Yandex Eda Retail Product Card",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def yandex_eda_card(
    product_id_or_url: Annotated[
        str,
        Field(
            min_length=1,
            max_length=400,
            description=(
                "Composite handle '<place_slug>/<product_id>' (from yandex_eda_search card_handle), "
                "full eda.yandex.ru/retail/<brand>/product/<id>?placeSlug=<place_slug> URL, "
                "or bare product public_id UUID paired with place_slug."
            ),
        ),
    ],
    place_slug: Annotated[
        str | None,
        Field(
            default=None,
            max_length=120,
            description="Retail store slug when passing a bare product public_id UUID.",
        ),
    ] = None,
    ctx: Context | None = None,
) -> YandexEdaCardResponse:
    """Fetch one Yandex Eda retail product card via Chrome CDP (/api/v2/menu/product).

    price_rub is the everyday ruble price (including unconditional store discounts)
    and is None when absent, out of stock, or conditional-only — never 0. Conditional
    Yandex Plus/Pay prices stay in plus_price_rub. Returns ingredients, shelf life,
    storage conditions, stock count, categories and KBZhU nutrition per 100 g.

    Full field list and error codes: `guide://yandex/yandex_eda_card`.
    """
    log_event("yandex_eda_card.start", input=product_id_or_url[:80], place_slug=place_slug)
    try:
        ref = parser.parse_card_reference(product_id_or_url, place_slug=place_slug)
        if ref is None:
            raise_tool_error(
                BadRequestError(
                    f"could not resolve (place_slug, product_id) from {product_id_or_url!r}; "
                    "pass '<place_slug>/<product_id>', a full eda.yandex.ru/retail/.../product/<id>?placeSlug=... URL, "
                    "or a bare public_id UUID together with place_slug"
                )
            )
        resolved_place, resolved_pid = ref
        lat, lon = current_location().search_point(
            configured=(_settings.lat, _settings.lon), moscow=(DEFAULT_MOSCOW_LAT, DEFAULT_MOSCOW_LON)
        )
        cache_key = f"card:{resolved_place}:{resolved_pid}:{lat}:{lon}"
        cached = _cache.get(cache_key)
        if cached is not None:
            payload, tier = cached, "cache"
        else:
            payload = await _cdp_fetch_card(resolved_place, resolved_pid, ctx=ctx)
            tier = "cdp_fetch"

        try:
            card, warnings = parser.parse_card_response(
                payload,
                requested_place_slug=resolved_place,
                requested_public_id=resolved_pid,
                tier=tier,
            )
        except ValueError as exc:
            if tier == "cache":
                _cache.invalidate(cache_key)
            raise_tool_error(ParserDriftError(f"yandex_eda_card: {exc}", provider="yandex_eda"))

        drift = R.shape_drift_warning(payload, CARD_REQUIRED_KEYS, source="yandex_eda_card")
        if drift:
            warnings.append(drift)

        attached = R.attach_meta(
            card.model_dump(by_alias=True, exclude={"meta"}),
            R.bound_warnings(warnings),
            source="yandex_eda_card",
        )
        card.meta = MetaOut(**attached["_meta"])
        if tier == "cdp_fetch" and card.meta.healthy:
            _cache.set(cache_key, payload)
        return card
    except ToolError:
        raise
    except Exception as exc:
        log_event("yandex_eda_card.error", exc_type=type(exc).__name__)
        raise_tool_error_from(exc, f"yandex_eda_card failed: {type(exc).__name__}", provider="yandex_eda")


# END_BLOCK_MCP_TOOLS


# START_BLOCK_SELFCHECK
async def _selfcheck_probe_card(
    live_ref: tuple[str, str] | None,
    baseline: str,
    *,
    ctx: Context | None,
) -> dict[str, Any]:
    """Run the CDP card half of yandex_eda_selfcheck against a priced live canary."""
    if live_ref is None:
        return R.selfcheck_entry(
            "inconclusive",
            baseline=baseline,
            reason="upstream_prerequisite_unavailable",
            notes=["search produced no live (place_slug, product_id) to probe card"],
        )
    p_slug, pid = live_ref
    try:
        card_payload = await _cdp_fetch_card(p_slug, pid, ctx=ctx)
    except Exception as exc:
        return R.selfcheck_error_entry(exc, baseline=baseline)
    try:
        card, card_warnings = parser.parse_card_response(
            card_payload,
            requested_place_slug=p_slug,
            requested_public_id=pid,
            tier="cdp_fetch",
        )
    except ValueError as exc:
        return R.selfcheck_entry("drift", baseline=baseline, reason="parse_smoke_failed", notes=[str(exc)])

    live_sig = R.shape_signature(card_payload)
    drift = R.diff_keys(CARD_SHAPE_REFERENCE, live_sig)
    card_health_warns = R.health_warnings(card_warnings)
    if not card.title:
        return R.selfcheck_entry("drift", baseline=baseline, reason="parse_smoke_failed", notes=["card missing title"])
    if card.is_available is not False and (reason := R.price_gate(1, 1 if card.price_rub is not None else 0)):
        return R.selfcheck_entry(
            "drift",
            baseline=baseline,
            reason=reason,
            priced=0,
            notes=[f"active card {p_slug}/{pid} has no readable everyday price"],
        )
    if card_health_warns:
        return R.selfcheck_entry(
            "drift",
            baseline=baseline,
            reason="parse_smoke_failed",
            priced=1 if card.price_rub is not None else 0,
            notes=card_health_warns[:5],
        )
    return R.selfcheck_entry(
        "healthy",
        baseline=baseline,
        priced=1 if card.price_rub is not None else 0,
        notes=[f"card {p_slug}/{pid} parsed"],
        shape_added=drift["added"],
    )


async def yandex_eda_selfcheck(ctx: Context | None = None) -> YandexEdaSelfcheckResponse:
    """Uncached tri-state CLI canary chaining Tier-1 retail search into CDP card probe; not an MCP tool."""
    log_event("yandex_eda_selfcheck.start")
    checks: dict[str, dict[str, Any]] = {}
    search_baseline = "eda-fts-shop-v1"
    card_baseline = "eda-menu-product-v2"
    live_ref: tuple[str, str] | None = None

    try:
        search_payload = await _post_json(
            FTS_SEARCH_URL,
            "yandex_eda_selfcheck.search",
            {
                "text": _settings.selfcheck_query,
                "location": {"latitude": _settings.lat, "longitude": _settings.lon},
                "selector": "shop",
            },
        )
    except Exception as exc:
        checks["search"] = R.selfcheck_error_entry(exc, baseline=search_baseline)
    else:
        try:
            items, stores_count, search_warnings, is_empty = parser.parse_fts_search_response(search_payload, limit=10)
        except ValueError as exc:
            checks["search"] = R.selfcheck_entry(
                "drift", baseline=search_baseline, reason="parse_smoke_failed", notes=[str(exc)]
            )
        else:
            if is_empty or not items:
                checks["search"] = R.selfcheck_entry(
                    "drift",
                    baseline=search_baseline,
                    reason="empty_search",
                    notes=[f"evergreen query {_settings.selfcheck_query!r} yielded 0 retail items"],
                )
            else:
                priced = [it for it in items if it.price_rub is not None]
                priced_canaries = [it for it in priced if it.place_slug and it.product_id]
                fallback_canaries = [it for it in items if it.place_slug and it.product_id]
                canary = (
                    priced_canaries[0] if priced_canaries else (fallback_canaries[0] if fallback_canaries else None)
                )
                if canary is not None and canary.place_slug and canary.product_id:
                    live_ref = (canary.place_slug, canary.product_id)
                live_sig = R.shape_signature(search_payload)
                drift = R.diff_keys(SEARCH_SHAPE_REFERENCE, live_sig)
                search_health_warns = R.health_warnings(search_warnings)
                if drift_warn := R.shape_drift_warning(
                    search_payload, SEARCH_REQUIRED_KEYS, source="yandex_eda_search"
                ):
                    checks["search"] = R.selfcheck_entry(
                        "drift",
                        baseline=search_baseline,
                        reason="shape_drift",
                        notes=[drift_warn],
                        shape_missing=drift["missing"],
                        shape_added=drift["added"],
                    )
                elif reason := R.price_gate(len(items), len(priced)):
                    checks["search"] = R.selfcheck_entry(
                        "drift",
                        baseline=search_baseline,
                        reason=reason,
                        priced=0,
                        notes=["no retail item carried a readable everyday price"],
                    )
                elif search_health_warns:
                    checks["search"] = R.selfcheck_entry(
                        "drift",
                        baseline=search_baseline,
                        reason="parse_smoke_failed",
                        priced=len(priced),
                        notes=search_health_warns[:5],
                    )
                else:
                    checks["search"] = R.selfcheck_entry(
                        "healthy",
                        baseline=search_baseline,
                        priced=len(priced),
                        notes=[f"{len(items)} items across {stores_count} stores, {len(priced)} priced"],
                        shape_added=drift["added"],
                    )

    checks["card"] = await _selfcheck_probe_card(live_ref, card_baseline, ctx=ctx)
    result_dict = R.selfcheck_result(
        "yandex_eda",
        checks,
        required=("search", "card"),
        server_version=SERVER_VERSION,
        server_started_at=SERVER_STARTED_AT,
        process_id=None,
    )
    log_event("yandex_eda_selfcheck.done", status=result_dict.get("status"))
    return YandexEdaSelfcheckResponse(**result_dict, cache_stats=_cache.stats.as_dict())


# END_BLOCK_SELFCHECK

apply_compact_output_schemas(mcp)
register_reference_resources(mcp)
