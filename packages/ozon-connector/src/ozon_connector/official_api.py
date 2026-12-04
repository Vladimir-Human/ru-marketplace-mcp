"""Opt-in read-only Ozon Seller API adapter.

Active ONLY when the operator supplies ``OZON_CLIENT_ID`` and ``OZON_API_KEY``
at runtime (or sets ``OZON_API_MODE=official``). When unset in default ``auto``
mode, every helper returns ``(None, None)`` immediately with zero network calls.

Verified official endpoints (docs.ozon.ru/api/seller, read-only):
- ``POST https://api-seller.ozon.ru/v3/product/info/list``
- ``POST https://api-seller.ozon.ru/v5/product/info/prices``
- ``POST https://api-seller.ozon.ru/v3/product/list``
- ``POST https://api-seller.ozon.ru/v1/review/list``

Scope honesty: Ozon Seller API reads ONLY the authenticated seller store's own
products, prices, and reviews (and ``/v1/review/list`` requires Premium Plus).
"""

# START_MODULE_CONTRACT
# PURPOSE: Adapt opt-in read-only Ozon Seller API endpoints into Ozon public MCP response models.
# SCOPE: Card, review and seller-catalog search reads over api-seller.ozon.ru; zero writes or stored credentials.
# DEPENDS: httpx; mcp_core.errors,official_api,resilience,logging; ozon_connector.models_output,settings.
# LINKS: M-OZON-OFFICIAL; M-OZON; M-OFFICIAL-API; R-OFFICIAL-API-OPTIN; R-NO-FABRICATION; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# try_card: Read seller product info (/v3/product/info/list) and prices (/v5/product/info/prices).
# try_reviews: Read seller reviews (/v1/review/list) filtered to the requested SKU without author identity.
# try_search: Search seller's own products in strict official mode; stay web/CDP in auto mode with an info note.
# END_MODULE_MAP

from __future__ import annotations

import logging
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx
from mcp_core import resilience as R
from mcp_core.errors import ConnectorError, NotFoundError, ParserDriftError, PermissionDeniedError, raise_tool_error
from mcp_core.logging import log_event
from mcp_core.official_api import (
    ApiMode,
    read_secret_env,
    request_json,
    resolve_api_mode,
    should_use_official,
)

from ozon_connector.models_output import (
    MetaOut,
    OzonCardResponse,
    OzonReviewItemOut,
    OzonReviewsResponse,
    OzonSearchItemOut,
    OzonSearchResponse,
)
from ozon_connector.settings import OzonSettings

OFFICIAL_HOSTS: frozenset[str] = frozenset({"api-seller.ozon.ru"})
_BASE = "https://api-seller.ozon.ru"
_INFO_LIST_URL = f"{_BASE}/v3/product/info/list"
_PRICES_URL = f"{_BASE}/v5/product/info/prices"
_PRODUCT_LIST_URL = f"{_BASE}/v3/product/list"
_REVIEW_LIST_URL = f"{_BASE}/v1/review/list"
_ENV_HINT = "OZON_CLIENT_ID and OZON_API_KEY"
_SCOPE_NOTE = "info:official_api_scope: Ozon Seller API reads only products in the authenticated seller account"


def _build_client(*, timeout_s: float, proxy: str | None) -> httpx.AsyncClient | None:
    """Seam for offline MockTransport injection; returns None in prod so request_json owns its client."""
    return None


def _resolve(settings: OzonSettings) -> tuple[ApiMode, str, str]:
    mode = resolve_api_mode(settings.api_mode, "OZON_API_MODE")
    client_id = read_secret_env(None, "OZON_CLIENT_ID")
    api_key = read_secret_env(None, "OZON_API_KEY")
    return mode, client_id, api_key


def _coerce_ozon_price(raw: Any) -> float | None:
    """Parse Ozon Seller API price strings (including 4-decimal '1000.0000') without fabricating 0."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if (val > 0 and val == val and val != float("inf")) else None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            dec = Decimal(text)
        except InvalidOperation:
            return None
        if not dec.is_finite() or dec <= 0:
            return None
        return float(dec)
    return None


def _headers(client_id: str, api_key: str) -> dict[str, str]:
    return {"Client-Id": client_id, "Api-Key": api_key, "Content-Type": "application/json"}


def _extract_items_array(data: Any, label: str) -> list[dict[str, Any]]:
    if not isinstance(data, dict):
        raise ParserDriftError(f"Ozon Seller API {label} response is not a JSON object", provider="ozon")
    raw = data.get("items")
    if raw is None and isinstance(data.get("result"), dict):
        raw = data["result"].get("items")
    if not isinstance(raw, list):
        raise ParserDriftError(f"Ozon Seller API {label} response missing items list", provider="ozon")
    return [row for row in raw if isinstance(row, dict)]


def _extract_availability(item: dict[str, Any]) -> bool | None:
    stocks = item.get("stocks")
    if not isinstance(stocks, dict):
        return None
    present = R.coerce_int(stocks.get("present"))
    if present is not None:
        return present > 0
    nested = stocks.get("stocks")
    if isinstance(nested, list):
        counts = [R.coerce_int(s.get("present")) for s in nested if isinstance(s, dict)]
        valid = [c for c in counts if c is not None]
        if valid:
            return sum(valid) > 0
    return None


def _extract_sku(item: dict[str, Any], fallback: int | None = None) -> int | None:
    direct = R.coerce_int(item.get("sku"))
    if direct is not None and direct > 0:
        return direct
    sources = item.get("sources")
    if isinstance(sources, list):
        for src in sources:
            if isinstance(src, dict):
                cand = R.coerce_int(src.get("sku"))
                if cand is not None and cand > 0:
                    return cand
    return fallback


async def _fetch_prices_by_product_id(
    settings: OzonSettings,
    headers: dict[str, str],
    product_ids: list[int],
    *,
    proxy: str | None,
    secrets: tuple[str, str],
) -> dict[int, dict[str, Any]]:
    if not product_ids:
        return {}
    client = _build_client(timeout_s=settings.timeout, proxy=proxy)
    resp = await request_json(
        "POST",
        _PRICES_URL,
        allowed_hosts=OFFICIAL_HOSTS,
        provider="ozon",
        headers=headers,
        json_body={"filter": {"product_id": [str(pid) for pid in product_ids], "visibility": "ALL"}, "limit": 100},
        timeout_s=settings.timeout,
        max_bytes=settings.max_body_bytes,
        proxy=proxy,
        client=client,
        extra_secrets=secrets,
    )
    rows = _extract_items_array(resp.data, "/v5/product/info/prices")
    out: dict[int, dict[str, Any]] = {}
    for row in rows:
        pid = R.coerce_int(row.get("product_id"))
        if pid is not None:
            out[pid] = row
    return out


# START_BLOCK_PUBLIC_ADAPTERS


async def try_card(
    settings: OzonSettings,
    sku_str: str,
    target_path: str,
    *,
    proxy: str | None,
) -> tuple[OzonCardResponse | None, str | None]:
    """Attempt ozon_card via Ozon Seller API /v3/product/info/list + /v5/product/info/prices."""
    try:
        mode, client_id, api_key = _resolve(settings)
        if not should_use_official(mode, bool(client_id and api_key), provider="ozon", env_hint=_ENV_HINT):
            return None, None
        sku_int = R.coerce_int(sku_str)
        if sku_int is None or sku_int <= 0:
            return None, None
        headers = _headers(client_id, api_key)
        secrets = (client_id, api_key)
        client = _build_client(timeout_s=settings.timeout, proxy=proxy)
        info_resp = await request_json(
            "POST",
            _INFO_LIST_URL,
            allowed_hosts=OFFICIAL_HOSTS,
            provider="ozon",
            headers=headers,
            json_body={"sku": [sku_int]},
            timeout_s=settings.timeout,
            max_bytes=settings.max_body_bytes,
            proxy=proxy,
            client=client,
            extra_secrets=secrets,
        )
        items = _extract_items_array(info_resp.data, "/v3/product/info/list")
        if not items:
            if mode == "auto":
                return (
                    None,
                    "info:official_api_fallback: SKU not in authenticated Ozon seller catalog; read via web/CDP",
                )
            raise NotFoundError(
                f"SKU {sku_int} was not found in the authenticated Ozon seller account",
                provider="ozon",
            )
        item = items[0]
        product_id = R.coerce_int(item.get("id"))
        price_val = _coerce_ozon_price(item.get("price"))
        old_val = _coerce_ozon_price(item.get("old_price"))
        if product_id is not None and product_id > 0:
            price_map = await _fetch_prices_by_product_id(settings, headers, [product_id], proxy=proxy, secrets=secrets)
            p_entry = price_map.get(product_id)
            if isinstance(p_entry, dict) and isinstance(p_entry.get("price"), dict):
                p_obj = p_entry["price"]
                v5_price = _coerce_ozon_price(p_obj.get("price"))
                v5_old = _coerce_ozon_price(p_obj.get("old_price"))
                if v5_price is not None:
                    price_val = v5_price
                if v5_old is not None:
                    old_val = v5_old
        price_orig = old_val if (old_val is not None and (price_val is None or old_val > price_val)) else None
        is_avail = _extract_availability(item)
        title_val = str(item.get("name") or "") or None
        warnings = R.validate_offer(
            {"title": title_val, "price": price_val, "in_stock": is_avail},
            require_title=False,
        )
        warnings.append(_SCOPE_NOTE)
        log_event("[M-OZON-OFFICIAL][BLOCK_PUBLIC_ADAPTERS] ozon_card.done", level=logging.DEBUG, sku=sku_int)
        card = OzonCardResponse(
            status="success",
            price=price_val,
            card_price=None,
            price_original=price_orig,
            customs_duty_rub=None,
            is_available=is_avail,
            rating_score=None,
            rating_count=None,
            title=title_val,
            seller=None,
            characteristics=[],
            url=f"https://www.ozon.ru{target_path}",
            tier_used="official_api",
        )
        card.meta = MetaOut(
            source="ozon_card",
            healthy=not R.health_warnings(warnings),
            warnings=warnings,
            source_tier="official_api",
        )
        return card, None
    except ConnectorError as exc:
        raise_tool_error(exc)


async def try_reviews(
    settings: OzonSettings,
    sku_str: str,
    target_path: str,
    limit: int,
    api_sort: str,
    *,
    proxy: str | None,
) -> tuple[OzonReviewsResponse | None, str | None]:
    """Attempt ozon_reviews via Ozon Seller API /v1/review/list (requires Premium Plus)."""
    try:
        mode, client_id, api_key = _resolve(settings)
        if not should_use_official(mode, bool(client_id and api_key), provider="ozon", env_hint=_ENV_HINT):
            return None, None
        sku_int = R.coerce_int(sku_str)
        headers = _headers(client_id, api_key)
        secrets = (client_id, api_key)
        client = _build_client(timeout_s=settings.timeout, proxy=proxy)
        # /v1/review/list sort_dir orders by published_at (not rating); keep DESC so
        # score_asc does not fetch the oldest store-wide reviews before client-side sorting.
        try:
            resp = await request_json(
                "POST",
                _REVIEW_LIST_URL,
                allowed_hosts=OFFICIAL_HOSTS,
                provider="ozon",
                headers=headers,
                json_body={"limit": 100, "sort_dir": "DESC", "status": "ALL"},
                timeout_s=settings.timeout,
                max_bytes=settings.max_body_bytes,
                proxy=proxy,
                client=client,
                extra_secrets=secrets,
            )
        except PermissionDeniedError:
            if mode == "auto":
                return (
                    None,
                    "info:official_api_fallback: Ozon /v1/review/list denied (Premium Plus required); read via web/CDP",
                )
            raise
        if not isinstance(resp.data, dict) or not isinstance(resp.data.get("reviews"), list):
            raise ParserDriftError("Ozon Seller API /v1/review/list response missing reviews list", provider="ozon")
        matched: list[OzonReviewItemOut] = []
        for raw in resp.data["reviews"]:
            if not isinstance(raw, dict):
                continue
            item_sku = R.coerce_int(raw.get("sku"))
            if sku_int is not None and item_sku != sku_int:
                continue
            score = R.coerce_int(raw.get("rating"))
            matched.append(
                OzonReviewItemOut(
                    score=score if (score is not None and 1 <= score <= 5) else None,
                    text=str(raw.get("text") or "")[:1500],
                    positive="",
                    negative="",
                    useful=None,
                    photos=R.coerce_int(raw.get("photos_amount")),
                    date=str(raw.get("published_at") or "") or None,
                    item_id=item_sku,
                )
            )
        if not matched and mode == "auto":
            return (
                None,
                "info:official_api_fallback: SKU has no reviews in authenticated Ozon seller account; read via web/CDP",
            )
        if api_sort == "score_desc":
            matched.sort(key=lambda r: -(r.score or 0))
        elif api_sort == "score_asc":
            matched.sort(key=lambda r: r.score or 99)
        sliced = matched[:limit]
        warnings = R.validate_review_block(
            {"returned": len(sliced), "reviews": [r.model_dump() for r in sliced], "reviews_count": None}
        )
        warnings.append(
            "info:official_api_scope: Ozon Seller API /v1/review/list returns only reviews for the authenticated seller account"
        )
        warnings.append(
            "info:official_api_partial_reviews: Ozon /v1/review/list scans one page (up to 100 newest store-wide "
            "reviews) filtered client-side by SKU; reviews_count is omitted"
        )
        rev_resp = OzonReviewsResponse(
            status="success",
            url=f"https://www.ozon.ru{target_path}",
            tier_used="official_api",
            sort=api_sort,
            rating_score=None,
            reviews_count=None,
            distribution={},
            pages_fetched=1,
            returned=len(sliced),
            partial=False,
            stop_reason=None,
            last_error=None,
            requested_limit=limit,
            reviews=sliced,
            requested_item_id=sku_int,
            own_reviews=sum(1 for r in sliced if sku_int is not None and r.item_id == sku_int),
            pool_variants={},
        )
        rev_resp.meta = MetaOut(
            source="ozon_reviews",
            healthy=not R.health_warnings(warnings),
            warnings=warnings,
            source_tier="official_api",
        )
        return rev_resp, None
    except ConnectorError as exc:
        raise_tool_error(exc)


async def try_search(
    settings: OzonSettings,
    query: str,
    page: int,
    *,
    proxy: str | None,
) -> tuple[OzonSearchResponse | None, str | None]:
    """Handle ozon_search routing: public web/CDP in auto mode, own-catalog filter in official mode."""
    try:
        mode, client_id, api_key = _resolve(settings)
        if not should_use_official(mode, bool(client_id and api_key), provider="ozon", env_hint=_ENV_HINT):
            return None, None
        if mode == "auto":
            return (
                None,
                "info:official_api_unsupported: Ozon Seller API lists only the authenticated seller's own catalog, "
                "not public Ozon search; used web/CDP",
            )
        headers = _headers(client_id, api_key)
        secrets = (client_id, api_key)
        client = _build_client(timeout_s=settings.timeout, proxy=proxy)
        list_resp = await request_json(
            "POST",
            _PRODUCT_LIST_URL,
            allowed_hosts=OFFICIAL_HOSTS,
            provider="ozon",
            headers=headers,
            json_body={"filter": {"visibility": "ALL"}, "limit": 100},
            timeout_s=settings.timeout,
            max_bytes=settings.max_body_bytes,
            proxy=proxy,
            client=client,
            extra_secrets=secrets,
        )
        list_items = _extract_items_array(list_resp.data, "/v3/product/list")
        pids = [pid for row in list_items if (pid := R.coerce_int(row.get("product_id"))) is not None and pid > 0]
        details: list[dict[str, Any]] = []
        if pids:
            info_resp = await request_json(
                "POST",
                _INFO_LIST_URL,
                allowed_hosts=OFFICIAL_HOSTS,
                provider="ozon",
                headers=headers,
                json_body={"product_id": pids[:100]},
                timeout_s=settings.timeout,
                max_bytes=settings.max_body_bytes,
                proxy=proxy,
                client=client,
                extra_secrets=secrets,
            )
            details = _extract_items_array(info_resp.data, "/v3/product/info/list")
        needle = query.strip().casefold()
        matched: list[OzonSearchItemOut] = []
        for item in details:
            title = str(item.get("name") or "")
            offer_id = str(item.get("offer_id") or "")
            if needle and needle not in title.casefold() and needle not in offer_id.casefold():
                continue
            sku = _extract_sku(item, fallback=R.coerce_int(item.get("id")))
            price = _coerce_ozon_price(item.get("price"))
            old_raw = _coerce_ozon_price(item.get("old_price"))
            orig = old_raw if (old_raw is not None and (price is None or old_raw > price)) else None
            canonical = f"/product/{sku}/" if sku else None
            primary_img = item.get("primary_image")
            image_url = primary_img if isinstance(primary_img, str) and primary_img.startswith("https://") else ""
            matched.append(
                OzonSearchItemOut(
                    sku=sku,
                    url=f"https://www.ozon.ru{canonical}" if canonical else None,
                    canonical_path=canonical,
                    card_input=canonical,
                    title=title or None,
                    price=price,
                    price_original=orig,
                    price_kind=None,
                    rating=None,
                    rating_count=None,
                    stock=None,
                    image_url=image_url,
                )
            )
        start = (page - 1) * 30
        delivered = matched[start : start + 30]
        warnings = R.validate_items([it.model_dump() for it in delivered], require_title=True) if delivered else []
        warnings.append(
            "info:official_api_seller_catalog_only: Ozon Seller API searched only the authenticated seller's own "
            "products, not public Ozon catalog"
        )
        search_resp = OzonSearchResponse(
            status="success",
            query=query,
            page=page,
            tier_used="official_api",
            count=len(delivered),
            parsed_count=len(matched),
            truncated=len(matched) > start + len(delivered),
            items=delivered,
        )
        search_resp.meta = MetaOut(
            source="ozon_search",
            healthy=not R.health_warnings(warnings),
            warnings=warnings,
            source_tier="official_api",
        )
        return search_resp, None
    except ConnectorError as exc:
        raise_tool_error(exc)


# END_BLOCK_PUBLIC_ADAPTERS
