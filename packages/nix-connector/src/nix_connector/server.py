"""NIX (nix.ru) MCP connector.

NIX is a Moscow PC hardware & computer supermarket answering anonymously over
plain HTTPS — no credentials, no TLS impersonation, no browser. Verified live
2026-12-03 on ``https://www.nix.ru/``.

Endpoints used:
  - ``GET /include/footer2.php`` — issues an anonymous ``PHPSESSID`` cookie
    required by NIX's ``FastSearch/goods`` endpoint.
  - ``POST /scripts/action.php/FastSearch/goods`` — text search returning UTF-8
    JSON containing an HTML results table, total match count, and pagination.
    Signed with NIX's public ``md5(urlencode_1251(PHPSESSID|...))`` checksum.
  - ``GET /goods.php?good_id=<id>`` — 301 canonical redirect to
    ``/autocatalog/<section>/<slug>_<id>.html`` (redirects to ``/price/index.html``
    for unknown ids, surfaced as ``NotFoundError``).
  - ``GET /autocatalog/<section>/<slug>_<id>.html`` — ``windows-1251`` HTML
    product card with retail, prepayment superprice, corporate non-cash price,
    stock status, and ``#PriceTable`` hardware specifications.

Data-truth invariants:
  - ``price_rub`` is always the everyday Moscow retail price («ЦЕНА») or
    ``None`` when absent — never ``0``.
  - ``superprice_rub`` («СУПЕРЦЕНА», requires online prepayment at specific
    branches) and ``corporate_price_rub`` («за б/н юрлицам») stay separate.
  - Only validated responses enter the in-process TTL cache (R-CACHE-VALIDATED).

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC. Use
``log_event`` (stderr).
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose read-only NIX product search, cp1251 product cards, and CLI selfcheck over anonymous HTTPS.
# SCOPE: Paced bounded HTTP reads, anonymous PHPSESSID bootstrap, strict host/shape validation, validated cache.
# DEPENDS: FastMCP; httpx; mcp_core transport/cache/errors/kit/resilience/resources; parser; models_output; settings.
# LINKS: M-NIX; M-NIX-PARSER; M-HTTP-TIER; R-NIX-CONNECTOR.prices; R-NIX-CONNECTOR.retry-hint; R-NIX-CONNECTOR.isolation; R-NO-FABRICATION; R-INPUT-TRUST; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; R-NO-MCP-LOGGING; R-STDOUT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _ensure_anon_cookie: Fetch and memoize an anonymous NIX storefront cookie from /include/footer2.php.
# _post_fast_search: Send a bounded, paced, signed POST to /scripts/action.php/FastSearch/goods.
# _fetch_search_json: Fetch and validate-cache FastSearch JSON, refreshing session once on null reply.
# _fetch_live_offers: Fetch and validate live goods.php?view=offers pricing without swallowing 429 or mismatches.
# _fetch_card_html: Follow only same-host, same-ID redirects; validate cp1251 cards and hydrate live offers before caching.
# nix_search: Search NIX catalog with Moscow store scope, pagination, and separate everyday/superprice.
# nix_card: Fetch one NIX product card by numeric good_id or nix.ru /autocatalog/ URL.
# nix_selfcheck: CLI-only tri-state drift canary chaining search into card.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
import re
import urllib.parse
from contextvars import ContextVar
from typing import Annotated, Any

import httpx
from fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations
from mcp_core import resilience as R
from mcp_core.cache import TTLCache
from mcp_core.errors import (
    BadRequestError,
    ConnectorError,
    NotFoundError,
    ParserDriftError,
    RateLimitedError,
    ToolError,
    TransportDownError,
    UpstreamTimeoutError,
    raise_tool_error,
    raise_tool_error_from,
)
from mcp_core.kit import url_on_hosts
from mcp_core.logging import log_event
from mcp_core.output_schema import apply_compact_output_schemas
from mcp_core.pacing import host_cooldowns
from mcp_core.redact import redact_error_text as _redact
from mcp_core.resources import register_reference_resources
from mcp_core.transport import (
    DEFAULT_USER_AGENT,
    BodyTooLargeError,
    RateLimiter,
    build_client,
    proxy_from_env,
    request_with_retries,
)
from pydantic import Field

from nix_connector import parser
from nix_connector.models_output import (
    MetaOut,
    NixCardResponse,
    NixProduct,
    NixSearchResponse,
    NixSelfcheckEntry,
    NixSelfcheckResponse,
)
from nix_connector.settings import get_settings

_settings = get_settings()

SERVER_VERSION = "3.1.1"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

SITE_BASE = parser.SITE_BASE
_STORE_RE = re.compile(r"^[a-zA-Z0-9_-]{1,40}$")

HEADERS = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9",
    "Referer": f"{SITE_BASE}/",
}

AJAX_HEADERS = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Accept-Language": "ru-RU,ru;q=0.9",
    "X-Requested-With": "XMLHttpRequest",
    "Referer": f"{SITE_BASE}/price/search_panel_ajax.html",
    "Origin": SITE_BASE,
}

mcp = FastMCP(
    name="nix-connector",
    version=SERVER_VERSION,
    instructions=(
        "Every tool's full field list and error codes are MCP resources (`guide://<source>/<tool>`); "
        "all error codes together are `marketplace://errors`."
    ),
)

_limiter = RateLimiter(min_gap_s=_settings.min_gap)
_cache: TTLCache[Any] = TTLCache(ttl_s=_settings.cache_ttl, max_entries=128)
_BYPASS_CACHE: ContextVar[bool] = ContextVar("_nix_bypass_cache", default=False)
_anon_cookie: str = ""
_cookie_lock = asyncio.Lock()


def _proxy() -> str | None:
    return (_settings.proxy.get_secret_value() or "").strip() or proxy_from_env("NIX_PROXY")


# START_BLOCK_HTTP_FETCH


def _raise_http_cooldown(status: int, url: str) -> None:
    if status == 429:
        # Report the pause already recorded by the shared HTTP tier, not an
        # independently parsed header or a new delay.
        remaining = host_cooldowns().remaining(urllib.parse.urlsplit(url).hostname or "")
        raise RateLimitedError("nix", retry_after_s=remaining or None)


async def _get_bytes_with_retries(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: dict[str, str] | None = None,
) -> tuple[int, bytes, str, str]:
    """Bounded GET via shared HTTP tier; report the recorded cooldown on 429."""
    resp = await request_with_retries(
        client,
        "GET",
        url,
        headers=headers or HEADERS,
        max_bytes=_settings.max_body_bytes,
        retries=_settings.net_retries,
        backoff_s=_settings.net_backoff_s,
        limiter=_limiter,
        error_body_max_bytes=64_000,
        provider="nix",
        label="nix_card",
    )
    _raise_http_cooldown(resp.status_code, url)
    return resp.status_code, resp.raw_bytes, resp.encoding, resp.location


async def _ensure_anon_cookie(client: httpx.AsyncClient, *, force_refresh: bool = False) -> str:
    """Obtain an anonymous storefront cookie from NIX ``/include/footer2.php``."""
    global _anon_cookie
    async with _cookie_lock:
        if _anon_cookie and not force_refresh:
            return _anon_cookie
        status, _raw, _enc, _loc = await _get_bytes_with_retries(client, f"{SITE_BASE}/include/footer2.php")
        if status == 429:
            raise_tool_error(RateLimitedError("nix"))
        if status != 200:
            raise_tool_error(
                TransportDownError(f"nix_search: cookie bootstrap HTTP {status}", provider="nix", status_code=status)
            )
        cookie_val = (client.cookies.get("PHPSESSID") or "").strip()
        if not cookie_val:
            raise_tool_error(
                TransportDownError("nix_search: NIX did not issue a PHPSESSID storefront cookie", provider="nix")
            )
        _anon_cookie = cookie_val
        return cookie_val


async def _post_fast_search(
    client: httpx.AsyncClient,
    anon_cookie: str,
    query: str,
    page: int,
    store: str,
) -> tuple[int, str]:
    """POST one signed FastSearch/goods request via shared ``request_with_retries`` (respects HostCooldowns)."""
    params: dict[str, Any] = {
        "fn": "0",
        "store": store,
        "sort": "0",
        "fts_sort": "0",
        "cartridges_sort": "+p5359+d",
        "page": str(page),
        "thumbnail_view": "2",
        "fts": "1",
        "new_goods": "0",
        "isManualShop": "0",
        "autoFTS": "0",
        "keywords": query,
    }
    data = {k: str(v) for k, v in params.items()}
    data["sign"] = parser.fast_search_sign(anon_cookie, params)
    url = f"{SITE_BASE}/scripts/action.php/FastSearch/goods"
    headers = {**AJAX_HEADERS, "Cookie": f"PHPSESSID={anon_cookie}"}

    resp = await request_with_retries(
        client,
        "POST",
        url,
        data=data,
        headers=headers,
        max_bytes=_settings.max_body_bytes,
        retries=_settings.net_retries,
        backoff_s=_settings.net_backoff_s,
        limiter=_limiter,
        error_body_max_bytes=64_000,
        provider="nix",
        label="nix_search",
    )
    _raise_http_cooldown(resp.status_code, url)
    return resp.status_code, resp.text


def _classify_http_status(status: int, body: str, label: str) -> None:
    if status == 429:
        raise_tool_error(RateLimitedError("nix"))
    if status == 404:
        raise_tool_error(NotFoundError(f"{label}: page not found", provider="nix"))
    if status >= 500:
        raise_tool_error(TransportDownError(f"{label}: upstream HTTP {status}", provider="nix", status_code=status))
    if status != 200:
        raise_tool_error(TransportDownError(f"{label}: unexpected HTTP {status}", provider="nix", status_code=status))
    if not body.strip():
        raise_tool_error(TransportDownError(f"{label}: empty response body", provider="nix"))


def _cacheable_search(payload: Any, page: int) -> bool:
    """Admit only parser-validated, healthy FastSearch payloads into the TTL cache (R-CACHE-VALIDATED)."""
    try:
        parsed = parser.parse_search_payload(payload, page=page)
        if parsed["status"] not in (parser.ParseStatus.OK, parser.ParseStatus.EMPTY):
            return False
        items = parsed.get("items") or []
        if not items:
            return True
        if all(not (it.get("title") or it.get("price_rub")) for it in items):
            return False
        warnings = R.validate_items(items, require_title=True, absent_price="no_prices_on_page")
        warnings.extend(_refused_price_warnings(items))
        return not R.health_warnings(warnings)
    except Exception:
        return False


def _cacheable_card(entry: tuple[str, dict[str, Any], list[str]]) -> bool:
    """Admit only parser-validated, healthy card pages into the TTL cache (R-CACHE-VALIDATED)."""
    _url, parsed, extra_warnings = entry
    try:
        if extra_warnings and R.health_warnings(extra_warnings):
            return False
        if parsed["status"] != parser.ParseStatus.OK or not parsed.get("title"):
            return False
        if parsed.get("in_stock") is not False and parsed.get("price_rub") is None:
            return False
        warnings = (
            list(extra_warnings) + _refused_price_warnings([parsed]) + R.validate_offer(parsed, require_title=True)
        )
        return not R.health_warnings(warnings)
    except Exception:
        return False


async def _fetch_search_json(query: str, page: int, store: str) -> Any:
    """Fetch FastSearch/goods JSON with automatic one-shot session refresh and validated caching."""
    cache_key = f"search:{store}:{query.lower()}:p{page}"

    async def fetch() -> Any:
        log_event("nix_search.fetch", level=logging.DEBUG, logger_name=__name__, query=query, page=page)
        client = build_client(timeout_s=_settings.timeout, headers=HEADERS, proxy=_proxy())
        async with client:
            try:
                anon_cookie = await _ensure_anon_cookie(client, force_refresh=False)
                status, text = await _post_fast_search(client, anon_cookie, query, page, store)
                if status == 200 and text.strip() == "null":
                    # Expired/rotated anonymous PHPSESSID: refresh once and retry.
                    anon_cookie = await _ensure_anon_cookie(client, force_refresh=True)
                    status, text = await _post_fast_search(client, anon_cookie, query, page, store)
            except ToolError:
                raise
            except ConnectorError as exc:
                raise_tool_error(exc)
                raise AssertionError("unreachable") from exc  # pragma: no cover
            except httpx.TimeoutException as exc:
                detail = _redact(str(exc)).strip() or "(no message)"
                raise_tool_error(UpstreamTimeoutError(f"nix_search: {type(exc).__name__}: {detail}", provider="nix"))
                raise AssertionError("unreachable") from exc  # pragma: no cover
            except (httpx.TransportError, BodyTooLargeError) as exc:
                detail = _redact(str(exc)).strip() or "(no message)"
                raise_tool_error(TransportDownError(f"nix_search: {type(exc).__name__}: {detail}", provider="nix"))
                raise AssertionError("unreachable") from exc  # pragma: no cover

        _classify_http_status(status, text, "nix_search")
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise_tool_error(ParserDriftError(f"nix_search: response was not valid JSON ({exc})", provider="nix"))
            raise AssertionError("unreachable") from exc  # pragma: no cover
        if payload is None:
            raise_tool_error(
                TransportDownError("nix_search: FastSearch returned null after session refresh", provider="nix")
            )
        return payload

    if _BYPASS_CACHE.get():
        return await fetch()
    return await _cache.get_or_fetch(cache_key, fetch, cache_if=lambda payload: _cacheable_search(payload, page))


async def _fetch_live_offers(
    client: httpx.AsyncClient,
    offers_url: str,
    *,
    referer: str,
    expected_good_id: str,
) -> tuple[dict[str, Any] | None, str | None]:
    """Hydrate live NIX prices/stock from ``goods.php?view=offers`` without swallowing 429 or mismatches."""
    offers_headers = {**HEADERS, "Referer": referer, "X-Requested-With": "XMLHttpRequest"}
    log_event("nix_card.offers_fetch", level=logging.DEBUG, logger_name=__name__, good_id=expected_good_id)
    try:
        status, raw, enc, _loc = await _get_bytes_with_retries(client, offers_url, headers=offers_headers)
    except (RateLimitedError, ToolError):
        raise
    except (httpx.TimeoutException, httpx.TransportError, BodyTooLargeError) as exc:
        return (
            None,
            f"live_offers_unavailable: live offers hydration failed ({type(exc).__name__}); "
            "prices come from cached static HTML",
        )
    if status in (401, 403, 503) and parser.looks_like_captcha(parser.decode_nix_html(raw, enc)):
        _guard_parse_status(parser.ParseStatus.CAPTCHA, "nix_card")
    if status != 200:
        return (
            None,
            f"live_offers_unavailable: live offers hydration returned HTTP {status}; "
            "prices come from cached static HTML",
        )
    offers_html = parser.decode_nix_html(raw, enc)
    if not offers_html.strip():
        return (
            None,
            "live_offers_unavailable: live offers hydration returned an empty body; "
            "prices come from cached static HTML",
        )
    offers = parser.parse_offers_fragment(offers_html, expected_good_id=expected_good_id)
    if offers["status"] in (parser.ParseStatus.CAPTCHA, parser.ParseStatus.CARD_MISMATCH):
        _guard_parse_status(offers["status"], "nix_card")
    if offers["status"] != parser.ParseStatus.OK:
        return (
            None,
            "live_offers_unavailable: live offers markup was absent; prices come from cached static HTML",
        )
    return offers, None


async def _fetch_card_html(good_id: str, canonical_url: str | None) -> tuple[str, dict[str, Any], list[str]]:
    """Fetch a NIX product card page (resolving numeric good_id via /goods.php 301 and hydrating live offers)."""
    cache_key = f"card:{canonical_url or good_id}"

    async def fetch() -> tuple[str, dict[str, Any], list[str]]:
        client = build_client(timeout_s=_settings.timeout, headers=HEADERS, proxy=_proxy(), follow_redirects=False)
        async with client:
            try:
                target_url = canonical_url
                if not target_url:
                    lookup = f"{SITE_BASE}/goods.php?good_id={good_id}"
                    log_event("nix_card.resolve", level=logging.DEBUG, logger_name=__name__, url=lookup)
                    st, _raw, _enc, loc = await _get_bytes_with_retries(client, lookup)
                    if st == 429:
                        raise_tool_error(RateLimitedError("nix"))
                    if st == 404:
                        raise_tool_error(NotFoundError(f"no NIX product with good_id={good_id}", provider="nix"))
                    if st in (301, 302) and loc:
                        target = urllib.parse.urljoin(f"{SITE_BASE}/", loc.strip())
                        if not url_on_hosts(target, parser.ALLOWED_HOSTS):
                            raise_tool_error(
                                TransportDownError(
                                    f"nix_card: refused off-host redirect to {_redact(target)}",
                                    provider="nix",
                                    status_code=st,
                                )
                            )
                        redirect_id, resolved = parser.is_valid_card_redirect(target)
                        if resolved and redirect_id == good_id:
                            target_url = resolved
                        else:
                            target_path = urllib.parse.urlsplit(target).path
                            if target_path.startswith("/price/"):
                                # Unknown/deleted good_id redirects to /price/index.html on NIX.
                                raise_tool_error(
                                    NotFoundError(f"no NIX product with good_id={good_id}", provider="nix")
                                )
                            raise_tool_error(
                                TransportDownError(
                                    f"nix_card: unexpected redirect target {_redact(target_path)}",
                                    provider="nix",
                                    status_code=st,
                                )
                            )
                    else:
                        raise_tool_error(
                            TransportDownError(
                                f"nix_card: unexpected HTTP {st} resolving good_id={good_id}",
                                provider="nix",
                                status_code=st,
                            )
                        )
                assert target_url is not None
                log_event("nix_card.fetch", level=logging.DEBUG, logger_name=__name__, url=target_url)
                status, raw, enc, _loc = await _get_bytes_with_retries(client, target_url)
                html = parser.decode_nix_html(raw, enc)
                _classify_http_status(status, html, "nix_card")
                parsed = parser.parse_card(html, good_id=good_id, url=target_url)
                extra_warnings: list[str] = []
                if parsed["status"] == parser.ParseStatus.OK and parsed.get("title"):
                    resolved_gid = str(parsed.get("good_id") or good_id)
                    offers_url = parser.extract_offers_url(html, expected_good_id=resolved_gid)
                    if offers_url:
                        offers, warn = await _fetch_live_offers(
                            client,
                            offers_url,
                            referer=target_url,
                            expected_good_id=resolved_gid,
                        )
                        if offers is not None:
                            parsed = parser.merge_live_offers(parsed, offers)
                        elif warn:
                            extra_warnings.append(warn)
            except ToolError:
                raise
            except ConnectorError as exc:
                raise_tool_error(exc)
                raise AssertionError("unreachable") from exc  # pragma: no cover
            except httpx.TimeoutException as exc:
                detail = _redact(str(exc)).strip() or "(no message)"
                raise_tool_error(UpstreamTimeoutError(f"nix_card: {type(exc).__name__}: {detail}", provider="nix"))
                raise AssertionError("unreachable") from exc  # pragma: no cover
            except (httpx.TransportError, BodyTooLargeError) as exc:
                detail = _redact(str(exc)).strip() or "(no message)"
                raise_tool_error(TransportDownError(f"nix_card: {type(exc).__name__}: {detail}", provider="nix"))
                raise AssertionError("unreachable") from exc  # pragma: no cover

        return target_url, parsed, extra_warnings

    if _BYPASS_CACHE.get():
        return await fetch()
    return await _cache.get_or_fetch(cache_key, fetch, cache_if=_cacheable_card)


# END_BLOCK_HTTP_FETCH
# START_BLOCK_VALIDATION


def _guard_parse_status(status: str, label: str) -> None:
    if status == parser.ParseStatus.CAPTCHA:
        raise_tool_error(RateLimitedError("nix", retry_after_s=120.0))
    if status == parser.ParseStatus.CARD_MISMATCH:
        raise_tool_error(
            ParserDriftError(f"{label}: conflicting NIX product IDs on the requested card", provider="nix")
        )
    if status in (parser.ParseStatus.NO_PRODUCTS_FOUND, parser.ParseStatus.EMPTY_CARD):
        raise_tool_error(
            ParserDriftError(
                f"{label}: expected NIX product markup was absent — upstream structure may have changed",
                provider="nix",
            )
        )


def _refused_price_warnings(rows: list[dict[str, Any]]) -> list[str]:
    out: list[str] = []
    for role, key in (
        ("everyday retail price", "price_text"),
        ("conditional superprice", "superprice_text"),
        ("corporate non-cash price", "corporate_price_text"),
    ):
        refused = [str(row[key]) for row in rows if row.get(key)]
        if refused:
            out.append(
                f"price_unparseable: {len(refused)}/{len(rows)} items affected "
                f"(the {role} did not parse to a number, e.g. {refused[0]!r})"
            )
    return out


def _to_product(raw: dict[str, Any]) -> NixProduct:
    return NixProduct(
        good_id=str(raw.get("good_id") or ""),
        title=str(raw.get("title") or ""),
        price_rub=raw.get("price_rub"),
        superprice_rub=raw.get("superprice_rub"),
        in_stock=raw.get("in_stock"),
        in_stock_now=raw.get("in_stock_now"),
        availability=str(raw.get("availability") or ""),
        url=str(raw.get("url") or ""),
    )


# END_BLOCK_VALIDATION
# START_BLOCK_TOOLS


@mcp.tool(
    name="nix_search",
    annotations=ToolAnnotations(
        title="NIX Product Search",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def nix_search(
    query: Annotated[
        str,
        Field(
            min_length=2,
            max_length=200,
            description="Search query (model, part number, or Russian term), e.g. 'i5-14600K', 'Ryzen 7 9700X', 'B850'.",
        ),
    ],
    page: Annotated[
        int, Field(default=1, ge=1, le=20, description="1-based result page number (up to 100 items/page upstream).")
    ] = 1,
    limit: Annotated[int, Field(default=20, ge=1, le=50, description="Maximum products to return from the page.")] = 20,
    ctx: Context | None = None,
) -> NixSearchResponse:
    """Search NIX (nix.ru), a Moscow PC hardware supermarket, via FastSearch.

    Each item separates `price_rub` (everyday Moscow retail «ЦЕНА» — quote and
    rank this one) from `superprice_rub` (conditional prepayment/branch
    «СУПЕРЦЕНА», never ranked as everyday). `availability` distinguishes
    immediate store shelf stock (`ЕСТЬ`, `in_stock_now=True`) from scheduled
    warehouse supply dates (`08.12`, `in_stock_now=False`).

    Use `nix_card(good_id_or_url)` for the non-cash corporate price
    (`corporate_price_rub`, «за б/н юрлицам»), brand/SKU, and full `#PriceTable`
    hardware specifications.

    price_rub is None when absent — never 0; zero results is NOT an error and
    returns an empty healthy answer with `info:no_results` in meta.warnings.

    Full field list and error codes: `guide://nix/nix_search`.
    """
    text = (query or "").strip()
    if len(text) < 2:
        raise_tool_error(BadRequestError("query must be at least 2 characters"))
    store = _settings.store.strip()
    if not _STORE_RE.fullmatch(store):
        raise_tool_error(BadRequestError(f"invalid NIX_STORE value {store!r}"))

    log_event("nix_search.start", query=text, page=page, limit=limit, store=store)
    try:
        payload = await _fetch_search_json(text, page, store)
        parsed = parser.parse_search_payload(payload, page=page)
        _guard_parse_status(parsed["status"], "nix_search")

        raw_all: list[dict[str, Any]] = list(parsed.get("items") or [])
        if raw_all and all(not (it.get("title") or it.get("price_rub")) for it in raw_all):
            raise_tool_error(
                ParserDriftError(
                    f"nix_search: {len(raw_all)} items arrived without any title or price — markup drifted",
                    provider="nix",
                )
            )

        items: list[NixProduct] = []
        raw_items: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for raw in raw_all:
            if len(items) >= limit:
                break
            prod = _to_product(raw)
            if prod.good_id:
                if prod.good_id in seen_ids:
                    continue
                seen_ids.add(prod.good_id)
            items.append(prod)
            raw_items.append(raw)

        warnings: list[str] = []
        if parsed["status"] == parser.ParseStatus.EMPTY:
            warnings.append(f"info:no_results: NIX found no products for {text!r}")
        if items:
            warnings.extend(
                R.validate_items([p.model_dump() for p in items], require_title=True, absent_price="no_prices_on_page")
            )
            warnings.extend(_refused_price_warnings(raw_items))

        log_event("nix_search.done", query=text, returned=len(items), total=parsed.get("total"))
        return NixSearchResponse(
            query=text,
            page=page,
            page_count=parsed.get("page_count"),
            total_available=parsed.get("total"),
            has_next_page=bool(parsed.get("has_next_page")),
            returned=len(items),
            store=store,
            items=items,
            meta=MetaOut(
                source="nix_search",
                healthy=not R.health_warnings(warnings),
                warnings=warnings,
                extraction="fast_search",
            ),
        )
    except ToolError:
        raise
    except Exception as exc:
        log_event("nix_search.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"nix_search failed: {exc}"), provider="nix")


@mcp.tool(
    name="nix_card",
    annotations=ToolAnnotations(
        title="NIX Product Card",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def nix_card(
    good_id_or_url: Annotated[
        str,
        Field(
            min_length=1,
            max_length=350,
            description=(
                "Numeric NIX good_id (e.g. '756942') or full product URL on "
                "https://www.nix.ru/autocatalog/..._<id>.html — take it from nix_search results."
            ),
        ),
    ],
    ctx: Context | None = None,
) -> NixCardResponse:
    """Fetch full detail for one NIX product: retail/superprice/corporate prices, stock, and hardware specs.

    Decodes NIX's ``windows-1251`` product page anonymously over HTTPS. Input is
    strictly shape- and host-validated before any network request.

    price_rub is the everyday Moscow retail price (None when absent — never 0);
    superprice_rub (prepayment/branch «СУПЕРЦЕНА») and corporate_price_rub
    («за б/н юрлицам») are kept strictly separate. Monthly credit figures are
    never treated as prices.

    Full field list and error codes: `guide://nix/nix_card`.
    """
    good_id, canonical_url = parser.parse_card_target(good_id_or_url)
    if not good_id:
        raise_tool_error(
            BadRequestError(
                f"invalid good_id_or_url {good_id_or_url!r}: expected numeric good_id or "
                "https://www.nix.ru/autocatalog/..._<id>.html URL"
            )
        )

    log_event("nix_card.start", good_id=good_id)
    try:
        resolved_url, parsed, extra_warnings = await _fetch_card_html(good_id, canonical_url)
        _guard_parse_status(parsed["status"], "nix_card")
        if not parsed.get("title"):
            raise_tool_error(ParserDriftError(f"nix_card: no title found for good_id={good_id}", provider="nix"))

        warnings: list[str] = list(extra_warnings)
        if parsed.get("price_rub") is None and not parsed.get("price_text"):
            if parsed.get("in_stock") is False:
                warnings.append("info:out_of_stock_no_price: item is out of stock with no listed everyday price")
            else:
                warnings.append("no_price: no usable everyday price on the card (item may be unavailable)")
        warnings.extend(_refused_price_warnings([parsed]))
        warnings.extend(R.validate_offer(parsed, require_title=True))

        log_event("nix_card.done", good_id=good_id, price=parsed.get("price_rub"), warnings=len(warnings))
        return NixCardResponse(
            good_id=str(parsed.get("good_id") or good_id),
            title=str(parsed.get("title") or ""),
            brand=str(parsed.get("brand") or ""),
            sku=str(parsed.get("sku") or ""),
            spec_summary=str(parsed.get("spec_summary") or ""),
            price_rub=parsed.get("price_rub"),
            superprice_rub=parsed.get("superprice_rub"),
            corporate_price_rub=parsed.get("corporate_price_rub"),
            in_stock=parsed.get("in_stock"),
            availability=str(parsed.get("availability") or ""),
            specs=dict(parsed.get("specs") or {}),
            url=str(parsed.get("url") or resolved_url),
            image=str(parsed.get("image") or ""),
            meta=MetaOut(
                source="nix_card",
                healthy=not R.health_warnings(warnings),
                warnings=warnings,
                extraction="card_html",
            ),
        )
    except ToolError:
        raise
    except Exception as exc:
        log_event("nix_card.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"nix_card failed: {exc}"), provider="nix")


# END_BLOCK_TOOLS
# START_BLOCK_SELFCHECK


# CLI-only drift canary: ``marketplace-mcp doctor`` imports and calls nix_selfcheck()
# directly. Deliberately NOT registered as an MCP tool.
async def nix_selfcheck(ctx: Context | None = None) -> NixSelfcheckResponse:
    """Probe NIX FastSearch and cp1251 product card parsing and return a tri-state verdict."""
    log_event("nix_selfcheck.start")
    checks: dict[str, NixSelfcheckEntry] = {}
    probe_target: str | None = None

    token = _BYPASS_CACHE.set(True)
    try:
        try:
            search = await nix_search(query=_settings.selfcheck_query, page=1, limit=5, ctx=None)
            priced = [item for item in search.items if item.price_rub is not None]
            reason = R.price_gate(len(search.items), len(priced))
            if reason is None and not search.items:
                reason = "empty_search"
            elif reason is None and not search.meta.healthy:
                reason = "unhealthy"
            healthy = bool(search.items) and bool(priced) and search.meta.healthy
            notes = [] if healthy else (list(search.meta.warnings) or ["search parsed but produced no priced items"])
            checks["search"] = NixSelfcheckEntry.model_validate(
                {
                    "state": "healthy" if healthy else "drift",
                    "detail": (
                        f"extraction={search.meta.extraction} returned={search.returned} "
                        f"total={search.total_available} priced={len(priced)}"
                    ),
                    "notes": notes,
                    "reason": reason,
                    "priced": len(priced),
                }
            )
            for item in search.items:
                if item.price_rub is not None and (item.url or item.good_id):
                    probe_target = item.url or item.good_id
                    break
            if not probe_target:
                for item in search.items:
                    if item.url or item.good_id:
                        probe_target = item.url or item.good_id
                        break
        except Exception as exc:
            err_entry = R.selfcheck_error_entry(exc, baseline=_settings.selfcheck_query)
            err_entry["detail"] = _redact(str(exc))[:200]
            checks["search"] = NixSelfcheckEntry.model_validate(err_entry)

        if probe_target:
            try:
                card = await nix_card(good_id_or_url=probe_target, ctx=None)
                healthy = bool(card.title) and card.price_rub is not None and card.meta.healthy
                notes = (
                    [] if healthy else (list(card.meta.warnings) or ["card parsed but lacked title or everyday price"])
                )
                checks["card"] = NixSelfcheckEntry.model_validate(
                    {
                        "state": "healthy" if healthy else "drift",
                        "detail": f"title={card.title[:35]!r} price={card.price_rub} in_stock={card.in_stock}",
                        "notes": notes,
                        "reason": (
                            None
                            if healthy
                            else (
                                "no_prices"
                                if card.price_rub is None
                                else ("title_missing" if not card.title else "unhealthy")
                            )
                        ),
                    }
                )
            except Exception as exc:
                err_entry = R.selfcheck_error_entry(exc, baseline=probe_target)
                err_entry["detail"] = _redact(str(exc))[:200]
                checks["card"] = NixSelfcheckEntry.model_validate(err_entry)
        else:
            checks["card"] = NixSelfcheckEntry.model_validate(
                {
                    "state": "inconclusive",
                    "detail": "skipped: search returned no product id/URL to probe",
                    "notes": ["card probe depends on a live item from search"],
                    "reason": "skipped",
                }
            )
    finally:
        _BYPASS_CACHE.reset(token)

    states = {entry.state for entry in checks.values()}
    if "drift" in states:
        status = "drift_detected"
    elif states == {"healthy"}:
        status = "success"
    else:
        status = "inconclusive"

    try:
        tool_count = len(await mcp.list_tools())
    except Exception:
        tool_count = 0

    log_event("nix_selfcheck.done", status=status, checks=len(checks))
    return NixSelfcheckResponse(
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
