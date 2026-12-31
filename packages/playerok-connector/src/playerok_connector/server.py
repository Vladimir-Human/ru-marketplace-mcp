"""Playerok.com MCP connector.

Playerok is a Russian digital & gaming C2C marketplace whose web client reads
two anonymous public HTTPS JSON endpoints:
  - ``POST https://api.playerok.com/v1/catalog/items`` — catalog search
  - ``POST https://playerok.com/graphql`` — single-item product card

Data-truth & C2C privacy invariants:
  - **Currency discipline:** Only genuine RUB quotes populate ``price_rub``.
    Non-RUB quotes populate ``price_native`` + ``currency`` leaving
    ``price_rub=None``. Missing or zero prices are ``None``, never ``0``.
  - **C2C privacy (``R-NO-PERSONAL-DATA``):** Seller usernames, user ids,
    avatars, profile URLs and buyer reviews are never exposed; only aggregate
    ``seller_rating`` (``None`` when unrated) and ``seller_review_count``
    appear.
  - **Delivery & status clarity:** ``category``, ``delivery_type``
    (``obtainingType``), ``auto_delivery`` (``isAutomated``), ``is_official``
    and ``availability`` (from ``ItemStatus``) keep rentals/accounts/top-ups
    distinct from full game keys, and sold/inactive cards clear stale promo
    fields.

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC.
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose read-only Playerok.com catalog search, product cards and CLI-only tri-state selfcheck.
# SCOPE: Paced anonymous HTTPS REST + GraphQL with HostCooldowns, strict host/id guards and validated caching.
# DEPENDS: FastMCP; httpx; mcp_core cache/errors/http/kit/logging/output_schema/pacing/redact/resilience/resources/sources/http_tier; parser; models_output; settings.
# LINKS: M-PLAYEROK; M-PLAYEROK-PARSER; M-PLAYEROK-MODELS; M-PLAYEROK-SETTINGS; M-HTTP-TIER; M-PACING; M-CACHE; R-PLAYEROK-CONNECTOR; R-NO-FABRICATION; R-NO-PERSONAL-DATA; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; R-NAV-HOSTS.invariant.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _proxy: Resolve PLAYEROK_PROXY or standard HTTPS/ALL proxy env vars.
# _polite_wait: Enforce this connector's live pacing floor via mcp_core.kit.polite_wait.
# _request_raw: Paced, cooldown-aware, byte-capped HTTP POST with retries on transport/502-504 only (never 429).
# _request_json: Decode JSON and classify 429/404/403/5xx/HTML walls/drift while updating pacer and cooldowns.
# playerok_search: Search Playerok catalog via /v1/catalog/items with cursor pagination and sort/filters.
# playerok_card: Fetch one Playerok listing card via GraphQL with strict id/slug verification.
# playerok_selfcheck: Uncached CLI-only tri-state drift canary gated on R.price_gate; not an MCP tool.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import datetime
import json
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

from playerok_connector import parser
from playerok_connector.models_output import (
    MetaOut,
    PlayerokCardResponse,
    PlayerokSearchItemOut,
    PlayerokSearchResponse,
    PlayerokSelfcheckEntry,
    PlayerokSelfcheckResponse,
)
from playerok_connector.settings import get_settings

# START_BLOCK_RUNTIME_STATE
_settings = get_settings()

SERVER_VERSION = "3.1.2"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

SITE_BASE = parser.SITE_BASE
CATALOG_ITEMS_URL = "https://api.playerok.com/v1/catalog/items"
GRAPHQL_URL = "https://playerok.com/graphql"
ALLOWED_HOSTS: tuple[str, ...] = BY_NAME["playerok"].page_hosts if "playerok" in BY_NAME else parser.PAGE_HOSTS
_DEFAULT_429_COOLDOWN_S = 30.0
_min_gap = _settings.min_gap

HEADERS: dict[str, str] = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8",
    "Origin": SITE_BASE,
    "Referer": f"{SITE_BASE}/",
    "Content-Type": "application/json",
}

_CARD_GRAPHQL_QUERY = """
query item($id: UUID, $slug: String) {
  item(id: $id, slug: $slug) {
    id
    slug
    name
    description
    price
    rawPrice
    status
    priority
    isAutomated
    createdAt
    approvalDate
    attachments {
      id
      url
    }
    obtainingType {
      id
      name
      description
    }
    attributes
    game {
      id
      name
      slug
      type
    }
    category {
      id
      name
      slug
    }
    user {
      role
      rating
      testimonialCounter
      createdAt
    }
  }
}
"""

mcp = FastMCP(
    name="playerok-connector",
    version=SERVER_VERSION,
    instructions=(
        "Playerok.com digital & gaming C2C marketplace: search catalog listings and inspect individual product cards. "
        "Personal seller handles, user ids, avatars and buyer reviews are never exposed. "
        "Non-RUB quotes leave price_rub null (price_native + currency). "
        "Every tool's full field list and error codes are MCP resources (`guide://<source>/<tool>`); "
        "all error codes together are `marketplace://errors`."
    ),
)

_pacer = Pacer(_min_gap)
_cache: TTLCache[Any] = TTLCache(ttl_s=_settings.cache_ttl, max_entries=128)
# END_BLOCK_RUNTIME_STATE


# START_BLOCK_HTTP_TRANSPORT
def _proxy() -> str | None:
    return (_settings.proxy.get_secret_value() or "").strip() or proxy_from_env("PLAYEROK_PROXY")


async def _polite_wait() -> None:
    """Space Playerok requests via ``_min_gap`` (module seam for tests/runtime tuning)."""
    await polite_wait(_pacer, _min_gap)


def _url_host(url: str) -> str:
    try:
        return normalize_host(urllib.parse.urlsplit(url).hostname or "")
    except ValueError:
        return ""


# START_CONTRACT: _request_raw
# PURPOSE: Send one paced, cooldown-aware, byte-capped HTTP POST with retries on transport/502-504 only.
# INPUTS: URL, JSON body, optional extra headers and diagnostic label.
# OUTPUTS: Tuple of (status_code, body_text, response_headers_dict).
# SIDE_EFFECTS: Checks/updates host_cooldowns and _pacer; network I/O via httpx AsyncClient; never retries 429.
# END_CONTRACT: _request_raw
async def _request_raw(
    url: str,
    *,
    json_body: dict[str, Any],
    extra_headers: dict[str, str] | None = None,
    label: str = "playerok",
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
            log_event(f"[M-PLAYEROK][HTTP] {label} POST {url}", level=logging.DEBUG, logger_name=__name__)
            try:
                request = client.build_request("POST", url, json=json_body)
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
                    raise_tool_error(RateLimitedError("playerok", retry_after_s=cooldown_s))

                if response.status_code in RETRYABLE_STATUSES and attempt < retries:
                    last_result = result
                    await asyncio.sleep(backoff_s * (2**attempt))
                    continue
                return result
            except ToolError:
                raise
            except BodyTooLargeError as exc:
                raise_tool_error(TransportDownError(f"{label}: {_redact(str(exc))}", provider="playerok"))
                raise AssertionError("unreachable") from exc  # pragma: no cover
            except httpx.TimeoutException as exc:
                last_exc = exc
                if attempt == retries:
                    detail = _redact(str(exc)).strip() or "(timeout)"
                    raise_tool_error(
                        UpstreamTimeoutError(f"{label}: {type(exc).__name__}: {detail}", provider="playerok")
                    )
                    raise AssertionError("unreachable") from exc  # pragma: no cover
                await asyncio.sleep(backoff_s * (2**attempt))
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt == retries:
                    detail = _redact(str(exc)).strip() or "(no message)"
                    raise_tool_error(
                        TransportDownError(f"{label}: {type(exc).__name__}: {detail}", provider="playerok")
                    )
                    raise AssertionError("unreachable") from exc  # pragma: no cover
                await asyncio.sleep(backoff_s * (2**attempt))

    if last_result is not None:
        return last_result
    detail = _redact(str(last_exc)).strip() if last_exc else "(unknown error)"
    raise_tool_error(TransportDownError(f"{label}: {detail}", provider="playerok"))
    raise AssertionError("unreachable")  # pragma: no cover


async def _request_json(
    url: str,
    *,
    json_body: dict[str, Any],
    extra_headers: dict[str, str] | None = None,
    label: str = "playerok",
    allow_not_found: bool = False,
) -> Any:
    status, body, _headers = await _request_raw(url, json_body=json_body, extra_headers=extra_headers, label=label)
    if allow_not_found and status == 404:
        raise_tool_error(NotFoundError(f"{label}: listing not found on Playerok", provider="playerok"))
    if status in (401, 403, 418) or status >= 500 or 300 <= status < 400:
        _pacer.record_refusal()
        raise_tool_error(
            TransportDownError(f"{label}: upstream HTTP {status}", provider="playerok", status_code=status)
        )
    if status != 200:
        raise_tool_error(
            TransportDownError(f"{label}: unexpected HTTP {status}", provider="playerok", status_code=status)
        )
    if not body.strip():
        raise_tool_error(TransportDownError(f"{label}: empty response body", provider="playerok"))
    if parser.looks_like_wall_html(body):
        _pacer.record_refusal()
        raise_tool_error(
            TransportDownError(
                f"{label}: Playerok returned an HTML refusal/wall page instead of JSON", provider="playerok"
            )
        )
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise_tool_error(ParserDriftError(f"{label}: invalid JSON payload ({exc.msg})", provider="playerok"))
        raise AssertionError("unreachable") from exc  # pragma: no cover

    if allow_not_found and parser.is_graphql_not_found(payload):
        raise_tool_error(NotFoundError(f"{label}: listing not found on Playerok", provider="playerok"))

    _pacer.record_success()
    host = _url_host(url)
    if host:
        host_cooldowns().clear(host)
    return payload


def _search_body(
    query: str,
    *,
    sort_enum: str | None,
    cursor: str,
    has_discount: bool,
    only_official: bool,
    limit: int,
) -> dict[str, Any]:
    filt: dict[str, Any] = {"searchQuery": query}
    if has_discount:
        filt["hasDiscount"] = True
    if only_official:
        filt["onlyOfficial"] = True
    page: dict[str, Any] = {"size": limit}
    if cursor:
        page["cursor"] = cursor
    if sort_enum is not None:
        page["order"] = sort_enum
    return {"filter": filt, "page": page}


def _card_graphql_body(kind: str, value: str) -> dict[str, Any]:
    variables: dict[str, Any] = {"id": value} if kind == "id" else {"slug": value}
    return {"operationName": "item", "variables": variables, "query": _CARD_GRAPHQL_QUERY}


def _search_item_warnings(items: list[PlayerokSearchItemOut]) -> list[str]:
    if not items:
        return []
    all_oos = all(it.in_stock is False for it in items)
    if all_oos:
        base = [
            w
            for w in R.validate_items(items, require_title=True, price_key="price_native")
            if not w.startswith("instock_no_price")
        ]
        base.append("info: all_out_of_stock: all returned Playerok listings are currently sold or inactive")
        return base

    warnings = R.validate_items(items, require_title=True, price_key="price_native")
    has_rub = any(it.price_rub is not None for it in items)
    has_native = any(it.price_native is not None for it in items)
    if not has_native:
        warnings.append("no_prices: none of the returned Playerok listings carries a readable price")
    elif not has_rub:
        currencies = sorted({it.currency for it in items if it.currency})
        warnings.append(
            f"info: non_rub_currency: Playerok quoted offers in {', '.join(currencies) or 'non-RUB'}; price_rub left null"
        )
    return warnings


# END_BLOCK_HTTP_TRANSPORT


# START_BLOCK_MCP_TOOLS
@mcp.tool(
    name="playerok_search",
    title="Playerok Search",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def playerok_search(
    query: Annotated[
        str,
        Field(
            description="Search query for Playerok digital & gaming listings (e.g. 'Minecraft', 'Cyberpunk 2077').",
            min_length=1,
            max_length=200,
        ),
    ],
    sort: Annotated[
        str,
        Field(description="Sort order: default, price_asc, price_desc, or rating_desc."),
    ] = "default",
    cursor: Annotated[
        str,
        Field(
            description="Opaque cursor from a previous page's next_cursor (empty string for page 1).", max_length=512
        ),
    ] = "",
    has_discount: Annotated[
        bool,
        Field(description="When True, ask Playerok to return only discounted listings."),
    ] = False,
    only_official: Annotated[
        bool,
        Field(description="When True, ask Playerok to return only official verified seller listings."),
    ] = False,
    limit: Annotated[int, Field(description="Maximum listings to return on this page (1..36).", ge=1, le=36)] = 20,
    ctx: Context | None = None,
) -> PlayerokSearchResponse:
    """Search Playerok.com digital & gaming C2C listings via the public catalog REST API.

    Check ``category`` and ``delivery_type`` before comparing listings: rentals
    (``Аренда``), shared accounts and top-ups are distinct from full game keys.
    ``price_rub`` holds genuine RUB quotes only (non-RUB quotes populate
    ``price_native`` + ``currency`` with ``price_rub=None``; missing/zero is
    ``None``, never ``0``). Personal seller handles, user ids and avatars are
    never returned.

    Full field list and error codes: `guide://playerok/playerok_search`.
    """
    _ = ctx
    try:
        clean_query = query.strip()
        if not clean_query:
            raise_tool_error(BadRequestError("query must not be empty"))
        sort_norm = sort.strip().lower()
        if sort_norm not in parser.SORT_OPTIONS:
            allowed = ", ".join(sorted(parser.SORT_OPTIONS))
            raise_tool_error(BadRequestError(f"unsupported sort {sort!r}; expected one of: {allowed}"))
        sort_enum = parser.SORT_OPTIONS[sort_norm]
        clean_cursor = cursor.strip()
        cache_key = ("search", clean_query.lower(), sort_norm, clean_cursor, has_discount, only_official, limit)

        async def _fetch_and_parse() -> PlayerokSearchResponse:
            payload = await _request_json(
                CATALOG_ITEMS_URL,
                json_body=_search_body(
                    clean_query,
                    sort_enum=sort_enum,
                    cursor=clean_cursor,
                    has_discount=has_discount,
                    only_official=only_official,
                    limit=limit,
                ),
                label="playerok_search",
            )
            try:
                items, has_next, next_cursor, warnings = parser.parse_search_payload(payload)
            except ValueError as exc:
                raise_tool_error(ParserDriftError(f"playerok_search: {exc}", provider="playerok"))
                raise AssertionError("unreachable") from exc  # pragma: no cover

            trimmed = items[:limit]
            if not trimmed:
                warnings.append("info:no_results: Playerok reported zero listings matching this query")
            else:
                warnings.extend(_search_item_warnings(trimmed))
            resp = PlayerokSearchResponse(
                status="success",
                query=clean_query,
                sort=sort_norm,
                count=len(trimmed),
                has_next_page=has_next,
                next_cursor=next_cursor if has_next else None,
                items=trimmed,
            )
            resp.meta = MetaOut(
                source="playerok_search",
                healthy=not R.health_warnings(warnings),
                warnings=R.bound_warnings(warnings),
            )
            return resp

        return await _cache.get_or_fetch(cache_key, _fetch_and_parse, cache_if=lambda resp: resp.meta.healthy)
    except ToolError:
        raise
    except Exception as exc:
        log_event("playerok_search.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"playerok_search failed: {exc}"))
        raise AssertionError("unreachable") from exc  # pragma: no cover


@mcp.tool(
    name="playerok_card",
    title="Playerok Listing Card",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def playerok_card(
    item_id_or_url: Annotated[
        str,
        Field(
            description=(
                "Playerok item UUID, product slug (e.g. '2093788ce896-minecraft-java-bedrock-...') or "
                "a full https://playerok.com/products/<slug> URL."
            ),
            min_length=1,
            max_length=400,
        ),
    ],
    ctx: Context | None = None,
) -> PlayerokCardResponse:
    """Read one Playerok.com listing card via GraphQL with verified identity, status and delivery terms.

    Verifies that the returned GraphQL item's ``id`` or ``slug`` strictly matches
    the requested identifier (raising ``ParserDriftError`` uncached on any
    mismatch). Maps ``ItemStatus`` honestly (``APPROVED`` -> ``active``, ``SOLD``
    -> ``sold``, others -> ``inactive``), clears stale promo/discount fields on
    sold or inactive cards, keeps ``price_rub`` strictly for RUB quotes (never
    ``0``), and excludes personal seller usernames, user ids, avatars and buyer
    reviews (``R-NO-PERSONAL-DATA``).

    Full field list and error codes: `guide://playerok/playerok_card`.
    """
    _ = ctx
    try:
        ref = parser.extract_item_ref(item_id_or_url, allowed_hosts=ALLOWED_HOSTS)
        if ref is None:
            raise_tool_error(
                BadRequestError(
                    "item_id_or_url must be a Playerok UUID, product slug, or a "
                    "https://playerok.com/products/<slug> URL"
                )
            )
            raise AssertionError("unreachable")  # pragma: no cover
        req_kind, req_value = ref
        cache_key = ("card", req_kind, req_value)

        async def _fetch_and_parse() -> PlayerokCardResponse:
            path_hint = f"/products/{req_value}" if req_kind == "slug" else "/products"
            payload = await _request_json(
                GRAPHQL_URL,
                json_body=_card_graphql_body(req_kind, req_value),
                extra_headers={
                    "x-gql-op": "item",
                    "x-gql-path": path_hint,
                    "x-timezone-offset": "-180",
                    "Referer": f"{SITE_BASE}{path_hint}",
                },
                label="playerok_card",
                allow_not_found=True,
            )
            try:
                card, warnings = parser.parse_card_payload(payload, requested_kind=req_kind, requested_value=req_value)
            except ValueError as exc:
                raise_tool_error(ParserDriftError(f"playerok_card: {exc}", provider="playerok"))
                raise AssertionError("unreachable") from exc  # pragma: no cover

            card_dict = card.model_dump(by_alias=True, exclude={"meta"})
            offer_warnings = R.validate_offer(card_dict, require_title=True, price_key="price_native")
            all_warnings = [*offer_warnings, *warnings]
            card.meta = MetaOut(
                source="playerok_card",
                healthy=not R.health_warnings(all_warnings),
                warnings=R.bound_warnings(all_warnings),
            )
            return card

        return await _cache.get_or_fetch(cache_key, _fetch_and_parse, cache_if=lambda resp: resp.meta.healthy)
    except ToolError:
        raise
    except Exception as exc:
        log_event("playerok_card.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"playerok_card failed: {exc}"))
        raise AssertionError("unreachable") from exc  # pragma: no cover


# END_BLOCK_MCP_TOOLS


# START_BLOCK_SELFCHECK
async def playerok_selfcheck(ctx: Context | None = None) -> PlayerokSelfcheckResponse:
    """Tri-state drift canary for Playerok.com (CLI-only, uncached — NOT an MCP tool).

    Verifies live ``/v1/catalog/items`` search (gated on ``R.price_gate`` and
    ``R.validate_items``) and chains the first discovered slug into a live
    GraphQL card probe.
    """
    _ = ctx
    checks: dict[str, dict[str, Any]] = {}
    query = _settings.selfcheck_query
    first_slug: str | None = None

    try:
        search_payload = await _request_json(
            CATALOG_ITEMS_URL,
            json_body=_search_body(query, sort_enum=None, cursor="", has_discount=False, only_official=False, limit=10),
            label="playerok_selfcheck.search",
        )
        items, _has_next, _cursor, _warnings = parser.parse_search_payload(search_payload)
        identified = len(items)
        priced = sum(1 for it in items if it.price_rub is not None or it.price_native is not None)
        gate = R.price_gate(identified, priced)
        if identified == 0:
            checks["search"] = R.selfcheck_entry(
                "drift", baseline=f"query={query!r}", reason="empty_search", notes=["0 listings parsed"]
            )
        elif gate is not None:
            checks["search"] = R.selfcheck_entry(
                "drift",
                baseline=f"query={query!r}",
                reason=gate,
                notes=[f"{identified} listings parsed, 0 priced"],
                identified=identified,
                priced=priced,
            )
        else:
            item_warnings = R.validate_items(items, require_title=True, price_key="price_native")
            blocking = R.health_warnings(item_warnings)
            if blocking:
                checks["search"] = R.selfcheck_entry(
                    "drift",
                    baseline=f"query={query!r}",
                    reason="parse_smoke_failed",
                    notes=blocking[:4],
                    identified=identified,
                    priced=priced,
                )
            else:
                checks["search"] = R.selfcheck_entry(
                    "healthy",
                    baseline=f"query={query!r}",
                    notes=[f"{identified} listings ({priced} priced)"],
                    identified=identified,
                    priced=priced,
                )
                first_slug = items[0].slug or None
    except Exception as exc:
        checks["search"] = R.selfcheck_error_entry(exc, baseline=f"query={query!r}")

    if first_slug is None:
        checks["card"] = R.selfcheck_entry(
            "inconclusive",
            baseline="chained_from_search",
            reason="skipped",
            notes=["no listing slug discovered by search probe"],
        )
    else:
        try:
            card_payload = await _request_json(
                GRAPHQL_URL,
                json_body=_card_graphql_body("slug", first_slug),
                extra_headers={
                    "x-gql-op": "item",
                    "x-gql-path": f"/products/{first_slug}",
                    "x-timezone-offset": "-180",
                    "Referer": f"{SITE_BASE}/products/{first_slug}",
                },
                label="playerok_selfcheck.card",
                allow_not_found=True,
            )
            card, card_warnings = parser.parse_card_payload(
                card_payload, requested_kind="slug", requested_value=first_slug
            )
            R.observe("raw_card", card_payload)
            R.observe("card", card)
            blocking_card = R.health_warnings(card_warnings)
            if not card.title:
                checks["card"] = R.selfcheck_entry(
                    "drift", baseline=first_slug, reason="missing_title", notes=["card has no title"]
                )
            elif card.in_stock is not False and card.price_rub is None and card.price_native is None:
                checks["card"] = R.selfcheck_entry(
                    "drift", baseline=first_slug, reason="no_prices", notes=["active card has no readable price"]
                )
            elif blocking_card:
                checks["card"] = R.selfcheck_entry(
                    "drift", baseline=first_slug, reason="parse_smoke_failed", notes=blocking_card[:4]
                )
            else:
                checks["card"] = R.selfcheck_entry(
                    "healthy",
                    baseline=first_slug,
                    notes=[
                        f"price_rub={card.price_rub}, availability={card.availability}, delivery={card.delivery_type}",
                        *card_warnings[:2],
                    ],
                )
        except Exception as exc:
            checks["card"] = R.selfcheck_error_entry(exc, baseline=first_slug)

    summary = R.selfcheck_result("playerok", checks, required=("search", "card"))
    return PlayerokSelfcheckResponse(
        status=summary["status"],
        connector="playerok",
        checks={name: PlayerokSelfcheckEntry.model_validate(entry) for name, entry in summary["checks"].items()},
        server_version=SERVER_VERSION,
        server_started_at=SERVER_STARTED_AT,
        process_id=os.getpid(),
        config_loaded=True,
        tool_count=2,
    )


# END_BLOCK_SELFCHECK

apply_compact_output_schemas(mcp)
register_reference_resources(mcp)
