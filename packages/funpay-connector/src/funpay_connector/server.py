"""FunPay.com MCP connector.

FunPay is a Russian digital & gaming C2C exchange whose public catalog answers
over anonymous paced HTTPS:
  - ``POST https://funpay.com/games/promoFilter`` — game & section discovery
  - ``GET  https://funpay.com/lots/<section_id>/`` — digital lot offers (keys,
    gifts, accounts, offline activations, subscriptions, services)
  - ``GET  https://funpay.com/chips/<section_id>/`` — per-unit game currency
  - ``GET  https://funpay.com/{lots|chips}/offer?id=<id>`` — single offer card

Data-truth & C2C privacy invariants:
  - **Currency discipline:** Only genuine RUB quotes (``₽`` / ``rub``) populate
    ``price_rub``. Non-RUB quotes (USD/EUR/UAH/KZT) populate ``price_native``
    and ``currency``, leaving ``price_rub=None``. Missing/zero/OOS is ``None``,
    never ``0``.
  - **C2C privacy (``R-NO-PERSONAL-DATA``):** Seller usernames, user ids,
    avatars, online status, profile URLs and buyer review author names are
    never exposed; only aggregate ``seller_rating`` and ``seller_review_count``
    are returned.
  - **Delivery clarity:** ``game``, ``category``, ``section_type``,
    ``delivery_type``, ``unit_label`` (for ``/chips/`` per-unit quotes) and
    ``auto_delivery`` stay explicit so game currency or offline activations
    never pose as full game keys.

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC.
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose read-only FunPay.com game/section search, offer cards and CLI-only tri-state selfcheck.
# SCOPE: Paced anonymous HTTPS with HostCooldowns, strict host/id guards, validated caching and FastMCP wiring.
# DEPENDS: FastMCP; httpx; mcp_core cache/errors/http/kit/logging/output_schema/pacing/redact/resilience/resources/sources/http_tier; parser; models_output; settings.
# LINKS: M-FUNPAY; M-FUNPAY-PARSER; M-FUNPAY-MODELS; M-FUNPAY-SETTINGS; M-HTTP-TIER; M-PACING; M-CACHE; R-FUNPAY-CONNECTOR; R-NO-FABRICATION; R-NO-PERSONAL-DATA; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; R-NAV-HOSTS.invariant.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _proxy: Resolve FUNPAY_PROXY or standard HTTPS/ALL proxy env vars.
# _polite_wait: Enforce this connector's live pacing floor via mcp_core.kit.polite_wait.
# _request_raw: Paced, cooldown-aware, byte-capped HTTP GET/POST with retries on transport/502-504 only (never 429).
# _fetch_promo_filter: Query POST /games/promoFilter and decode {"html": "..."} safely.
# _fetch_html: Fetch an HTML page, classifying 429/404/403/5xx/walls and updating pacer/cooldowns.
# funpay_search: Search FunPay games/sections and return filtered offers with delivery/currency/privacy discipline.
# funpay_card: Fetch one FunPay lot or chips offer card with strict offer-id verification.
# funpay_selfcheck: Uncached CLI-only tri-state drift canary gated on R.price_gate; not an MCP tool.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
import urllib.parse
from typing import Annotated, Any, Literal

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
from mcp_core.pacing import Pacer, host_cooldowns, normalize_host
from mcp_core.redact import redact_error_text as _redact
from mcp_core.resources import register_reference_resources
from mcp_core.sources import BY_NAME
from mcp_core.transport.http_tier import (
    DEFAULT_USER_AGENT,
    RETRYABLE_STATUSES,
    BodyTooLargeError,
    build_client,
    proxy_from_env,
    read_capped_text,
)
from pydantic import Field

from funpay_connector import parser
from funpay_connector.models_output import (
    FunpayCardResponse,
    FunpayGameMatchOut,
    FunpaySearchItemOut,
    FunpaySearchResponse,
    FunpaySelfcheckEntry,
    FunpaySelfcheckResponse,
    MetaOut,
)
from funpay_connector.settings import get_settings

# START_BLOCK_RUNTIME_STATE
_settings = get_settings()

SERVER_VERSION = "3.1.2"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

SITE_BASE = parser.SITE_BASE
PROMO_FILTER_URL = f"{SITE_BASE}/games/promoFilter"
ALLOWED_HOSTS: tuple[str, ...] = BY_NAME["funpay"].page_hosts if "funpay" in BY_NAME else parser.ALLOWED_HOSTS
_DEFAULT_429_COOLDOWN_S = 30.0
_min_gap = _settings.min_gap

HEADERS: dict[str, str] = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8",
    "Referer": f"{SITE_BASE}/",
}

mcp = FastMCP(
    name="funpay-connector",
    version=SERVER_VERSION,
    instructions=(
        "FunPay.com digital & gaming C2C exchange: search games/sections (/lots/<id>/ and /chips/<id>/) "
        "and inspect individual offer cards. Personal seller handles, avatars, online status, profile URLs "
        "and buyer reviews are never exposed. Non-RUB quotes leave price_rub null (price_native + currency). "
        "Every tool's full field list and error codes are MCP resources (`guide://<source>/<tool>`); "
        "all error codes together are `marketplace://errors`."
    ),
)

_pacer = Pacer(_min_gap)
_cache: TTLCache[Any] = TTLCache(ttl_s=_settings.cache_ttl, max_entries=128)
# END_BLOCK_RUNTIME_STATE


# START_BLOCK_HTTP_TRANSPORT
def _proxy() -> str | None:
    return (_settings.proxy.get_secret_value() or "").strip() or proxy_from_env("FUNPAY_PROXY")


async def _polite_wait() -> None:
    """Space FunPay requests via ``_min_gap`` (module seam for tests/runtime tuning)."""
    await polite_wait(_pacer, _min_gap)


def _url_host(url: str) -> str:
    try:
        return normalize_host(urllib.parse.urlsplit(url).hostname or "")
    except ValueError:
        return ""


# START_CONTRACT: _request_raw
# PURPOSE: Send one paced, cooldown-aware, byte-capped HTTP GET/POST with retries on transport/502-504 only.
# INPUTS: HTTP method, URL, optional form data, optional extra headers and diagnostic label.
# OUTPUTS: Tuple of (status_code, body_text, response_headers_dict).
# SIDE_EFFECTS: Checks/updates host_cooldowns and _pacer; network I/O via httpx AsyncClient; never retries 429.
# END_CONTRACT: _request_raw
async def _request_raw(
    method: str,
    url: str,
    *,
    form_data: dict[str, str] | None = None,
    extra_headers: dict[str, str] | None = None,
    label: str = "funpay",
) -> tuple[int, str, dict[str, str]]:
    host = _url_host(url)
    cooldowns = host_cooldowns()
    if host:
        active = cooldowns.active(host)
        if active is not None:
            raise_tool_error(RateLimitedError(host, retry_after_s=active.remaining_s))

    headers = dict(HEADERS)
    if extra_headers:
        headers.update(extra_headers)
    client = build_client(timeout_s=_settings.timeout, headers=headers, proxy=_proxy())
    retries = _settings.net_retries
    backoff_s = _settings.net_backoff_s
    last_exc: Exception | None = None
    last_result: tuple[int, str, dict[str, str]] | None = None

    async with client:
        for attempt in range(retries + 1):
            await _polite_wait()
            log_event(f"[M-FUNPAY][HTTP] {label} {method} {url}", level=logging.DEBUG, logger_name=__name__)
            try:
                request = client.build_request(method, url, data=form_data)
                response = await client.send(request, stream=True)
                try:
                    resp_headers = {k.lower(): v for k, v in response.headers.items()}
                    limit = (
                        min(_settings.max_body_bytes, 64_000)
                        if response.status_code >= 400
                        else _settings.max_body_bytes
                    )
                    text = await read_capped_text(response, limit)
                    result = (response.status_code, text, resp_headers)
                finally:
                    await response.aclose()

                if response.status_code == 429:
                    _pacer.record_refusal()
                    delay = parse_retry_after(resp_headers.get("retry-after"))
                    cooldown_s = delay if (delay is not None and delay > 0) else _DEFAULT_429_COOLDOWN_S
                    if host:
                        cooldowns.record(host, cooldown_s, reason="rate_limited", status_code=429)
                    raise_tool_error(RateLimitedError("funpay", retry_after_s=cooldown_s))

                if response.status_code in RETRYABLE_STATUSES and attempt < retries:
                    last_result = result
                    await asyncio.sleep(backoff_s * (2**attempt))
                    continue
                return result
            except ToolError:
                raise
            except BodyTooLargeError as exc:
                raise_tool_error(TransportDownError(f"{label}: {_redact(str(exc))}", provider="funpay"))
                raise AssertionError("unreachable") from exc  # pragma: no cover
            except httpx.TimeoutException as exc:
                last_exc = exc
                if attempt == retries:
                    detail = _redact(str(exc)).strip() or "(timeout)"
                    raise_tool_error(
                        UpstreamTimeoutError(f"{label}: {type(exc).__name__}: {detail}", provider="funpay")
                    )
                    raise AssertionError("unreachable") from exc  # pragma: no cover
                await asyncio.sleep(backoff_s * (2**attempt))
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt == retries:
                    detail = _redact(str(exc)).strip() or "(no message)"
                    raise_tool_error(TransportDownError(f"{label}: {type(exc).__name__}: {detail}", provider="funpay"))
                    raise AssertionError("unreachable") from exc  # pragma: no cover
                await asyncio.sleep(backoff_s * (2**attempt))

    if last_result is not None:
        return last_result
    detail = _redact(str(last_exc)).strip() if last_exc else "(unknown error)"
    raise_tool_error(TransportDownError(f"{label}: {detail}", provider="funpay"))
    raise AssertionError("unreachable")  # pragma: no cover


def _record_ok(url: str) -> None:
    _pacer.record_success()
    host = _url_host(url)
    if host:
        host_cooldowns().clear(host)


async def _fetch_promo_filter(query: str, *, label: str = "funpay_search.games") -> list[FunpayGameMatchOut]:
    status, body, _headers = await _request_raw(
        "POST",
        PROMO_FILTER_URL,
        form_data={"query": query},
        extra_headers={
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "X-Requested-With": "XMLHttpRequest",
            "Origin": SITE_BASE,
        },
        label=label,
    )
    if status in (401, 403, 418) or status >= 500 or 300 <= status < 400:
        _pacer.record_refusal()
        raise_tool_error(TransportDownError(f"{label}: upstream HTTP {status}", provider="funpay", status_code=status))
    if status != 200:
        raise_tool_error(
            TransportDownError(f"{label}: unexpected HTTP {status}", provider="funpay", status_code=status)
        )
    if not body.strip():
        raise_tool_error(TransportDownError(f"{label}: empty response body", provider="funpay"))
    if parser.looks_like_wall_html(body):
        _pacer.record_refusal()
        raise_tool_error(TransportDownError(f"{label}: FunPay returned an anti-bot wall page", provider="funpay"))
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise_tool_error(ParserDriftError(f"{label}: invalid JSON from promoFilter ({exc.msg})", provider="funpay"))
        raise AssertionError("unreachable") from exc  # pragma: no cover
    if not isinstance(payload, dict) or not isinstance(payload.get("html"), str):
        raise_tool_error(ParserDriftError(f"{label}: promoFilter JSON lacks string 'html' field", provider="funpay"))
    _record_ok(PROMO_FILTER_URL)
    return parser.parse_promo_filter_games(payload["html"])


async def _fetch_html(url: str, *, label: str, allow_not_found: bool = False) -> str:
    status, body, _headers = await _request_raw("GET", url, label=label)
    if allow_not_found and status == 404:
        raise_tool_error(NotFoundError(f"{label}: offer or section not found on FunPay (HTTP 404)", provider="funpay"))
    if status in (401, 403, 418) or status >= 500 or 300 <= status < 400:
        _pacer.record_refusal()
        raise_tool_error(TransportDownError(f"{label}: upstream HTTP {status}", provider="funpay", status_code=status))
    if status != 200:
        raise_tool_error(
            TransportDownError(f"{label}: unexpected HTTP {status}", provider="funpay", status_code=status)
        )
    if not body.strip():
        raise_tool_error(TransportDownError(f"{label}: empty response body", provider="funpay"))
    if parser.looks_like_wall_html(body):
        _pacer.record_refusal()
        raise_tool_error(TransportDownError(f"{label}: FunPay returned an anti-bot wall page", provider="funpay"))
    _record_ok(url)
    return body


def _search_item_warnings(items: list[FunpaySearchItemOut]) -> list[str]:
    if not items:
        return []
    all_oos = all(it.in_stock is False for it in items)
    if all_oos:
        base = [
            w
            for w in R.validate_items(items, require_title=True, price_key="price_native")
            if not w.startswith("instock_no_price")
        ]
        base.append("info: all_out_of_stock: all returned FunPay listings are currently out of stock")
        return base

    warnings = R.validate_items(items, require_title=True, price_key="price_native")
    has_rub = any(it.price_rub is not None for it in items)
    has_native = any(it.price_native is not None for it in items)
    if not has_native:
        warnings.append("no_prices: none of the returned FunPay listings carries a readable price")
    elif not has_rub:
        currencies = sorted({it.currency for it in items if it.currency})
        warnings.append(
            f"info: non_rub_currency: FunPay quoted offers in {', '.join(currencies) or 'non-RUB'}; price_rub left null"
        )
    return warnings


# END_BLOCK_HTTP_TRANSPORT


async def _run_funpay_search(
    clean_query: str,
    section_id: int | None,
    section_type: Literal["lots", "chips"],
    auto_delivery_only: bool,
    sort_norm: str,
    limit: int,
) -> FunpaySearchResponse:
    matched_games: list[FunpayGameMatchOut] = []
    resolved_sec_id = section_id
    resolved_sec_type: Literal["lots", "chips"] = section_type
    filter_tokens: list[str] = []
    warnings: list[str] = []

    if resolved_sec_id is None:
        matched_games = await _fetch_promo_filter(clean_query, label="funpay_search.promoFilter")
        words = clean_query.split()
        if not matched_games and len(words) > 1:
            fallback_q = " ".join(words[:-1])
            matched_games = await _fetch_promo_filter(fallback_q, label="funpay_search.promoFilter_prefix")
        if not matched_games:
            warnings.append("info:no_results: FunPay reported no games or sections matching this query")
            resp = FunpaySearchResponse(
                status="success",
                query=clean_query,
                sort=sort_norm,
                count=0,
                total_in_section=0,
                matched_games=[],
                items=[],
            )
            resp.meta = MetaOut(
                source="funpay_search",
                healthy=not R.health_warnings(warnings),
                warnings=R.bound_warnings(warnings),
            )
            return resp
        _game, chosen_sec, filter_tokens = parser.select_section_for_query(matched_games, clean_query)
        resolved_sec_id = chosen_sec.section_id
        resolved_sec_type = chosen_sec.section_type
    elif clean_query:
        filter_tokens = clean_query.split()

    sec_url = parser.build_section_url(resolved_sec_type, resolved_sec_id)
    html_body = await _fetch_html(sec_url, label="funpay_search.section", allow_not_found=True)
    try:
        raw_items, game_name, cat_name, unit_label, has_table = parser.parse_section_page(
            html_body, section_id=resolved_sec_id, section_type=resolved_sec_type
        )
    except ValueError as exc:
        raise_tool_error(ParserDriftError(f"funpay_search: {exc}", provider="funpay"))
        raise AssertionError("unreachable") from exc  # pragma: no cover

    filtered = parser.filter_and_sort_items(
        raw_items,
        filter_tokens=filter_tokens,
        auto_delivery_only=auto_delivery_only,
        sort=sort_norm,
    )
    trimmed = filtered[:limit]

    if not raw_items:
        if has_table:
            warnings.append("info:no_results: FunPay section currently has zero active offers")
        else:
            raise_tool_error(
                ParserDriftError("funpay_search: zero offers parsed without section table", provider="funpay")
            )
    elif not trimmed:
        warnings.append("info:no_results: zero offers in this FunPay section matched the text/auto-delivery filter")
    else:
        warnings.extend(_search_item_warnings(trimmed))

    if resolved_sec_type == "chips" and unit_label:
        warnings.append(f"info: per_unit_currency: prices in this chips section are quoted per {unit_label}")

    resp = FunpaySearchResponse(
        status="success",
        query=clean_query,
        resolved_game=game_name,
        resolved_category=cat_name,
        resolved_section_id=resolved_sec_id,
        resolved_section_type=resolved_sec_type,
        sort=sort_norm,
        count=len(trimmed),
        total_in_section=len(filtered),
        matched_games=matched_games[:10],
        items=trimmed,
    )
    resp.meta = MetaOut(
        source="funpay_search",
        healthy=not R.health_warnings(warnings),
        warnings=R.bound_warnings(warnings),
    )
    return resp


# START_BLOCK_MCP_TOOLS
@mcp.tool(
    name="funpay_search",
    title="FunPay Search",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def funpay_search(
    query: Annotated[
        str,
        Field(
            description=(
                "Game/section search text (e.g. 'Cyberpunk 2077 ключи', 'Steam', 'Minecraft') "
                "or filter substring when section_id is supplied."
            ),
            max_length=200,
        ),
    ] = "",
    section_id: Annotated[
        int | None,
        Field(
            description=(
                "Optional numeric FunPay section id from /lots/<id>/ or /chips/<id>/ (e.g. 1008 for Steam Keys, "
                "976 for Cyberpunk 2077 Keys). When omitted, promoFilter discovers matching games and sections first."
            ),
            ge=1,
            le=9_999_999_999,
        ),
    ] = None,
    section_type: Annotated[
        Literal["lots", "chips"],
        Field(
            description="Section family when section_id is given: 'lots' (items/keys/accounts) or 'chips' (currency)."
        ),
    ] = "lots",
    auto_delivery_only: Annotated[
        bool,
        Field(description="When True, keep only offers marked by FunPay with instant automatic delivery."),
    ] = False,
    sort: Annotated[
        str,
        Field(description="Sort order: default, price_asc, or price_desc."),
    ] = "default",
    limit: Annotated[int, Field(description="Maximum offers to return (1..50).", ge=1, le=50)] = 20,
    ctx: Context | None = None,
) -> FunpaySearchResponse:
    """Search FunPay.com games/sections and return concrete C2C digital offers.

    FunPay organizes offers by game and section (``/lots/<id>/`` and
    ``/chips/<id>/``) rather than a single flat cross-site index. When
    ``section_id`` is omitted, this tool queries ``/games/promoFilter`` first,
    lists all ``matched_games`` with their section ids, and reads the top
    matching section honestly. ``price_rub`` holds genuine RUB quotes only
    (non-RUB quotes populate ``price_native`` + ``currency`` with
    ``price_rub=None``; missing/zero is ``None``, never ``0``). Personal seller
    usernames, avatars and profile URLs are never returned.

    Full field list and error codes: `guide://funpay/funpay_search`.
    """
    _ = ctx
    try:
        clean_query = query.strip()
        if section_id is None and not clean_query:
            raise_tool_error(BadRequestError("provide a non-empty query or a valid section_id"))
        if section_id is not None and parser.validate_section_id(section_id) is None:
            raise_tool_error(BadRequestError("section_id must be a positive integer"))
        if section_type not in {"lots", "chips"}:
            raise_tool_error(BadRequestError("section_type must be 'lots' or 'chips'"))
        sort_norm = sort.strip().lower()
        if sort_norm not in parser.SORT_OPTIONS:
            allowed = ", ".join(sorted(parser.SORT_OPTIONS))
            raise_tool_error(BadRequestError(f"unsupported sort {sort!r}; expected one of: {allowed}"))

        cache_key = ("search", clean_query.lower(), section_id, section_type, auto_delivery_only, sort_norm, limit)
        return await _cache.get_or_fetch(
            cache_key,
            lambda: _run_funpay_search(clean_query, section_id, section_type, auto_delivery_only, sort_norm, limit),
            cache_if=lambda resp: resp.meta.healthy,
        )
    except ToolError:
        raise
    except Exception as exc:
        log_event("funpay_search.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"funpay_search failed: {exc}"))
        raise AssertionError("unreachable") from exc  # pragma: no cover


@mcp.tool(
    name="funpay_card",
    title="FunPay Offer Card",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def funpay_card(
    offer_id_or_url: Annotated[
        str,
        Field(
            description=(
                "FunPay offer id (numeric lot id like '82796224', chips id like '19342145-6-6-1415-4', "
                "'lot:<id>' / 'chip:<id>', or a full https://funpay.com/{lots|chips}/offer?id=... URL)."
            ),
            min_length=1,
            max_length=400,
        ),
    ],
    ctx: Context | None = None,
) -> FunpayCardResponse:
    """Read one FunPay.com offer card with verified offer id, delivery clarity and aggregate rating.

    Verifies that the returned card's ``data-offer`` / canonical offer id
    matches the requested id (raising ``ParserDriftError`` uncached on any
    mismatch). Keeps ``price_rub`` strictly for RUB quotes (non-RUB quotes set
    ``price_native`` + ``currency`` with ``price_rub=None``; missing/zero is
    ``None``, never ``0``). Never exposes personal seller handles, avatars,
    profile URLs or buyer review author names (``R-NO-PERSONAL-DATA``).

    Full field list and error codes: `guide://funpay/funpay_card`.
    """
    _ = ctx
    try:
        ref = parser.extract_offer_ref(offer_id_or_url, allowed_hosts=ALLOWED_HOSTS)
        if ref is None:
            raise_tool_error(
                BadRequestError(
                    "offer_id_or_url must be a valid FunPay lot/chips offer id or a "
                    "https://funpay.com/{lots|chips}/offer?id=... URL"
                )
            )
            raise AssertionError("unreachable")  # pragma: no cover
        offer_kind, offer_id = ref
        cache_key = ("card", offer_kind, offer_id)

        async def _fetch_and_parse() -> FunpayCardResponse:
            url = parser.build_offer_url(offer_kind, offer_id)
            html_body = await _fetch_html(url, label="funpay_card", allow_not_found=True)
            if parser.is_card_not_found(html_body):
                raise_tool_error(
                    NotFoundError(f"FunPay offer {offer_kind}:{offer_id} was not found", provider="funpay")
                )
            try:
                card, warnings = parser.parse_offer_card(html_body, requested_kind=offer_kind, requested_id=offer_id)
            except ValueError as exc:
                raise_tool_error(ParserDriftError(f"funpay_card: {exc}", provider="funpay"))
                raise AssertionError("unreachable") from exc  # pragma: no cover

            card_dict = card.model_dump(by_alias=True, exclude={"meta"})
            offer_warnings = R.validate_offer(card_dict, require_title=True, price_key="price_native")
            all_warnings = [*offer_warnings, *warnings]
            card.meta = MetaOut(
                source="funpay_card",
                healthy=not R.health_warnings(all_warnings),
                warnings=R.bound_warnings(all_warnings),
            )
            return card

        return await _cache.get_or_fetch(cache_key, _fetch_and_parse, cache_if=lambda resp: resp.meta.healthy)
    except ToolError:
        raise
    except Exception as exc:
        log_event("funpay_card.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"funpay_card failed: {exc}"))
        raise AssertionError("unreachable") from exc  # pragma: no cover


# END_BLOCK_MCP_TOOLS


# START_BLOCK_SELFCHECK
async def funpay_selfcheck(ctx: Context | None = None) -> FunpaySelfcheckResponse:
    """Tri-state drift canary for FunPay.com (CLI-only, uncached — NOT an MCP tool).

    Probes live game discovery (``promoFilter``), fetches the resolved section
    gated on ``R.price_gate`` and ``R.validate_items``, and chains the first
    discovered offer id into a live offer card probe.
    """
    _ = ctx
    checks: dict[str, dict[str, Any]] = {}
    query = _settings.selfcheck_query
    first_offer: tuple[Literal["lots", "chips"], str] | None = None

    try:
        games = await _fetch_promo_filter(query, label="funpay_selfcheck.games")
        R.observe("categories", {"categories": games})
        if not games:
            checks["search"] = R.selfcheck_entry(
                "drift", baseline=f"query={query!r}", reason="empty_search", notes=["0 games from promoFilter"]
            )
        else:
            _game, sec, _rem = parser.select_section_for_query(games, query)
            sec_url = parser.build_section_url(sec.section_type, sec.section_id)
            html_body = await _fetch_html(sec_url, label="funpay_selfcheck.section")
            items, _g, _c, _u, _tbl = parser.parse_section_page(
                html_body, section_id=sec.section_id, section_type=sec.section_type
            )
            identified = len(items)
            priced = sum(1 for it in items if it.price_rub is not None or it.price_native is not None)
            gate = R.price_gate(identified, priced)
            if identified == 0:
                checks["search"] = R.selfcheck_entry(
                    "drift", baseline=sec_url, reason="empty_search", notes=["0 offers parsed in canary section"]
                )
            elif gate is not None:
                checks["search"] = R.selfcheck_entry(
                    "drift",
                    baseline=sec_url,
                    reason=gate,
                    notes=[f"{identified} offers parsed, 0 priced"],
                    identified=identified,
                    priced=priced,
                )
            else:
                item_warnings = R.validate_items(items[:30], require_title=True, price_key="price_native")
                blocking = R.health_warnings(item_warnings)
                if blocking:
                    checks["search"] = R.selfcheck_entry(
                        "drift",
                        baseline=sec_url,
                        reason="parse_smoke_failed",
                        notes=blocking[:4],
                        identified=identified,
                        priced=priced,
                    )
                else:
                    checks["search"] = R.selfcheck_entry(
                        "healthy",
                        baseline=sec_url,
                        notes=[f"{identified} offers ({priced} priced) in {sec.section_type}/{sec.section_id}"],
                        identified=identified,
                        priced=priced,
                    )
                    first_offer = (items[0].offer_kind, items[0].offer_id)
    except Exception as exc:
        checks["search"] = R.selfcheck_error_entry(exc, baseline=f"query={query!r}")

    if first_offer is None:
        checks["card"] = R.selfcheck_entry(
            "inconclusive",
            baseline="chained_from_search",
            reason="skipped",
            notes=["no offer id discovered by search probe"],
        )
    else:
        kind, oid = first_offer
        baseline_card = f"{kind}:{oid}"
        try:
            card_html = await _fetch_html(
                parser.build_offer_url(kind, oid), label="funpay_selfcheck.card", allow_not_found=True
            )
            card, card_warnings = parser.parse_offer_card(card_html, requested_kind=kind, requested_id=oid)
            R.observe("card", card)
            blocking_card = R.health_warnings(card_warnings)
            if not card.title:
                checks["card"] = R.selfcheck_entry(
                    "drift", baseline=baseline_card, reason="missing_title", notes=["card has no title"]
                )
            elif card.in_stock is not False and card.price_rub is None and card.price_native is None:
                checks["card"] = R.selfcheck_entry(
                    "drift", baseline=baseline_card, reason="no_prices", notes=["active card has no readable price"]
                )
            elif blocking_card:
                checks["card"] = R.selfcheck_entry(
                    "drift", baseline=baseline_card, reason="parse_smoke_failed", notes=blocking_card[:4]
                )
            else:
                checks["card"] = R.selfcheck_entry(
                    "healthy",
                    baseline=baseline_card,
                    notes=[
                        f"price_rub={card.price_rub}, currency={card.currency}, availability={card.availability}",
                        *card_warnings[:2],
                    ],
                )
        except Exception as exc:
            checks["card"] = R.selfcheck_error_entry(exc, baseline=baseline_card)

    summary = R.selfcheck_result("funpay", checks, required=("search", "card"))
    return FunpaySelfcheckResponse(
        status=summary["status"],
        connector="funpay",
        checks={name: FunpaySelfcheckEntry.model_validate(entry) for name, entry in summary["checks"].items()},
        server_version=SERVER_VERSION,
        server_started_at=SERVER_STARTED_AT,
        process_id=os.getpid(),
        config_loaded=True,
        tool_count=2,
    )


# END_BLOCK_SELFCHECK

apply_compact_output_schemas(mcp)
register_reference_resources(mcp)
