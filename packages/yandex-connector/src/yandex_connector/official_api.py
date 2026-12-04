"""Opt-in read-only Yandex Market Partner API v2 adapter.

Active ONLY when the operator supplies ``YANDEX_MARKET_API_KEY`` (or
``YANDEX_API_KEY``) at runtime, or sets ``YANDEX_MARKET_API_MODE=official``.
When unset in default ``auto`` mode, every helper returns ``(None, None)``
immediately with zero network calls so keyless SSR behavior is 100% unchanged.

Verified official endpoints (yandex.ru/dev/market/partner-api/doc/ru, read-only):
- ``GET  https://api.partner.market.yandex.ru/v2/campaigns``
- ``POST https://api.partner.market.yandex.ru/v2/businesses/{businessId}/offer-mappings``
- ``POST https://api.partner.market.yandex.ru/v2/businesses/{businessId}/goods-feedback``

Scope honesty: Yandex Market Partner API v2 reads ONLY the authenticated
partner business's own offers and product feedbacks — never the public
cross-seller Yandex Market catalog.
"""

# START_MODULE_CONTRACT
# PURPOSE: Adapt opt-in read-only Yandex Market Partner API v2 endpoints into Yandex public MCP response models.
# SCOPE: Business catalog offer-mappings, card details, product feedbacks and seller-catalog search over api.partner.market.yandex.ru.
# DEPENDS: httpx; mcp_core.errors,official_api,resilience,logging; yandex_connector.models_output,settings,ssr; stdlib hashlib,logging,os,typing.
# LINKS: M-YANDEX-OFFICIAL; M-YANDEX; M-OFFICIAL-API; R-OFFICIAL-API-OPTIN; R-NO-FABRICATION; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# clear_caches: Reset process-local businessId discovery cache for tests.
# try_card: Read matching offer from business offer-mappings (+ optional goods-feedback).
# try_search: Search business offer-mappings in strict official mode; stay SSR in auto mode with an info note.
# END_MODULE_MAP

from __future__ import annotations

import hashlib
import logging
import os
from typing import Any

import httpx
from mcp_core import resilience as R
from mcp_core.errors import (
    BadRequestError,
    ConnectorError,
    NotFoundError,
    ParserDriftError,
    PermissionDeniedError,
    raise_tool_error,
)
from mcp_core.logging import log_event
from mcp_core.official_api import (
    ApiMode,
    read_secret_env,
    request_json,
    resolve_api_mode,
    should_use_official,
)

from yandex_connector import ssr
from yandex_connector.models_output import (
    MetaOut,
    YandexCardResponse,
    YandexProduct,
    YandexReview,
    YandexSearchResponse,
)
from yandex_connector.settings import YandexSettings

OFFICIAL_HOSTS: frozenset[str] = frozenset({"api.partner.market.yandex.ru"})
_BASE = "https://api.partner.market.yandex.ru/v2"
_ENV_HINT = "YANDEX_MARKET_API_KEY"
_SCOPE_NOTE = "info:official_api_scope: Yandex Market Partner API v2 reads only the authenticated business's own offers"
_BUSINESS_ID_CACHE: dict[str, str] = {}
_CACHE_SALT = os.urandom(16)


def clear_caches() -> None:
    """Clear in-memory discovered businessId cache."""
    _BUSINESS_ID_CACHE.clear()


def _build_client(*, timeout_s: float, proxy: str | None) -> httpx.AsyncClient | None:
    """Seam for offline MockTransport injection; returns None in prod so request_json owns its client."""
    return None


def _resolve(settings: YandexSettings) -> tuple[ApiMode, str]:
    mode = resolve_api_mode(settings.api_mode, "YANDEX_MARKET_API_MODE", "YANDEX_API_MODE")
    api_key = read_secret_env(None, "YANDEX_MARKET_API_KEY", "YANDEX_API_KEY")
    return mode, api_key


def _configured_business_id(settings: YandexSettings) -> str:
    for name in ("YANDEX_MARKET_BUSINESS_ID", "YANDEX_BUSINESS_ID"):
        if name in os.environ:
            return (os.environ.get(name) or "").strip()
    return (settings.business_id or "").strip()


async def _resolve_business_id(
    settings: YandexSettings,
    api_key: str,
    *,
    proxy: str | None,
    client: httpx.AsyncClient | None,
) -> str:
    configured = _configured_business_id(settings)
    if configured:
        if not configured.isdigit():
            raise BadRequestError(f"YANDEX_MARKET_BUSINESS_ID must be digits only, got {configured!r}")
        return configured
    cache_key = hashlib.pbkdf2_hmac("sha256", api_key.encode("utf-8"), _CACHE_SALT, 100_000).hex()
    cached = _BUSINESS_ID_CACHE.get(cache_key)
    if cached:
        return cached
    resp = await request_json(
        "GET",
        f"{_BASE}/campaigns",
        allowed_hosts=OFFICIAL_HOSTS,
        provider="yandex",
        headers={"Api-Key": api_key},
        timeout_s=settings.timeout,
        max_bytes=settings.max_body_bytes,
        retries=settings.net_retries,
        backoff_s=settings.net_backoff_s,
        proxy=proxy,
        client=client,
        extra_secrets=(api_key,),
    )
    if not isinstance(resp.data, dict) or not isinstance(resp.data.get("campaigns"), list):
        raise ParserDriftError("Yandex Partner API /v2/campaigns missing campaigns list", provider="yandex")
    for camp in resp.data["campaigns"]:
        if not isinstance(camp, dict):
            continue
        biz = camp.get("business")
        if isinstance(biz, dict):
            biz_id = R.coerce_int(biz.get("id"))
            if biz_id is not None and biz_id > 0:
                _BUSINESS_ID_CACHE[cache_key] = str(biz_id)
                return str(biz_id)
    raise NotFoundError(
        "no businessId found in Yandex Market Partner /v2/campaigns; set YANDEX_MARKET_BUSINESS_ID explicitly",
        provider="yandex",
    )


_MAX_OFFER_PAGES = 5


async def _fetch_offer_mappings(
    settings: YandexSettings,
    api_key: str,
    business_id: str,
    *,
    proxy: str | None,
    client: httpx.AsyncClient | None,
    target_pid: str | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    collected: list[dict[str, Any]] = []
    page_token = ""
    truncated = False
    for page_idx in range(_MAX_OFFER_PAGES):
        params: dict[str, Any] = {"limit": 200}
        if page_token:
            params["page_token"] = page_token
        resp = await request_json(
            "POST",
            f"{_BASE}/businesses/{business_id}/offer-mappings",
            allowed_hosts=OFFICIAL_HOSTS,
            provider="yandex",
            headers={"Api-Key": api_key, "Content-Type": "application/json"},
            params=params,
            json_body={},
            timeout_s=settings.timeout,
            max_bytes=settings.max_body_bytes,
            retries=settings.net_retries,
            backoff_s=settings.net_backoff_s,
            proxy=proxy,
            client=client,
            extra_secrets=(api_key,),
        )
        if not isinstance(resp.data, dict):
            raise ParserDriftError("Yandex Partner API offer-mappings response is not an object", provider="yandex")
        result = resp.data.get("result")
        if not isinstance(result, dict) or not isinstance(result.get("offerMappings"), list):
            raise ParserDriftError(
                "Yandex Partner API offer-mappings missing result.offerMappings list", provider="yandex"
            )
        rows = [row for row in result["offerMappings"] if isinstance(row, dict)]
        collected.extend(rows)
        if target_pid and any(target_pid in _mapping_ids(r) for r in rows):
            break
        paging = _as_dict(result.get("paging"))
        next_tok = str(paging.get("nextPageToken") or "").strip()
        if not next_tok:
            break
        if page_idx == _MAX_OFFER_PAGES - 1:
            truncated = True
            break
        page_token = next_tok
    return collected, truncated


def _extract_prices(offer: dict[str, Any]) -> tuple[float | None, float | None, str]:
    basic = offer.get("basicPrice")
    if not isinstance(basic, dict):
        return None, None, "RUR"
    price_rub = R.coerce_price(basic.get("value"))
    base_raw = R.coerce_price(basic.get("discountBase"))
    old_rub = base_raw if (base_raw is not None and (price_rub is None or base_raw > price_rub)) else None
    currency = str(basic.get("currencyId") or "RUR")
    return price_rub, old_rub, currency


def _first_picture(offer: dict[str, Any]) -> str:
    pics = offer.get("pictures")
    if isinstance(pics, list):
        for pic in pics:
            if isinstance(pic, str) and pic.startswith("https://"):
                return pic
    return ""


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _mapping_ids(entry: dict[str, Any]) -> tuple[str, str, str]:
    offer = _as_dict(entry.get("offer"))
    mapping = _as_dict(entry.get("mapping"))
    model_id = str(mapping.get("marketModelId") or "")
    sku_id = str(mapping.get("marketSku") or "")
    offer_id = str(offer.get("offerId") or "")
    return model_id, sku_id, offer_id


async def _fetch_feedbacks(
    settings: YandexSettings,
    api_key: str,
    business_id: str,
    model_id: int,
    *,
    proxy: str | None,
    client: httpx.AsyncClient | None,
) -> tuple[list[YandexReview], str | None]:
    try:
        resp = await request_json(
            "POST",
            f"{_BASE}/businesses/{business_id}/goods-feedback",
            allowed_hosts=OFFICIAL_HOSTS,
            provider="yandex",
            headers={"Api-Key": api_key, "Content-Type": "application/json"},
            json_body={"modelIds": [model_id]},
            timeout_s=settings.timeout,
            max_bytes=settings.max_body_bytes,
            retries=settings.net_retries,
            backoff_s=settings.net_backoff_s,
            proxy=proxy,
            client=client,
            extra_secrets=(api_key,),
        )
    except PermissionDeniedError:
        return [], "info:official_api_reviews_unavailable: Partner API goods-feedback scope denied for this key"
    if not isinstance(resp.data, dict) or not isinstance(resp.data.get("result"), dict):
        raise ParserDriftError("Yandex Partner API goods-feedback missing result object", provider="yandex")
    rows = resp.data["result"].get("feedbacks")
    if not isinstance(rows, list):
        raise ParserDriftError("Yandex Partner API goods-feedback missing result.feedbacks list", provider="yandex")
    reviews: list[YandexReview] = []
    for fb in rows[:20]:
        if not isinstance(fb, dict):
            continue
        stats = _as_dict(fb.get("statistics"))
        desc = _as_dict(fb.get("description"))
        rating = R.coerce_int(stats.get("rating"))
        reviews.append(
            YandexReview(
                rating=rating if (rating is not None and 1 <= rating <= 5) else None,
                date=str(fb.get("createdAt") or ""),
                pros=str(desc.get("advantages") or "")[:500],
                cons=str(desc.get("disadvantages") or "")[:500],
                comment=str(desc.get("comment") or "")[:1500],
            )
        )
    note = (
        "info:official_api_partial_reviews: Partner API goods-feedback returns one bounded page (up to 20 shown); "
        "review_count is omitted"
    )
    return reviews, note


# START_BLOCK_PUBLIC_ADAPTERS


async def try_card(
    settings: YandexSettings,
    pid: str,
    include_reviews: bool,
    *,
    proxy: str | None,
) -> tuple[YandexCardResponse | None, str | None]:
    """Attempt yandex_card via Yandex Market Partner API v2 offer-mappings + goods-feedback."""
    try:
        mode, api_key = _resolve(settings)
        if not should_use_official(mode, bool(api_key), provider="yandex", env_hint=_ENV_HINT):
            return None, None
        client = _build_client(timeout_s=settings.timeout, proxy=proxy)
        business_id = await _resolve_business_id(settings, api_key, proxy=proxy, client=client)
        mappings, truncated = await _fetch_offer_mappings(
            settings, api_key, business_id, proxy=proxy, client=client, target_pid=pid
        )
        matched = next((m for m in mappings if pid in _mapping_ids(m)), None)
        if matched is None:
            if mode == "auto":
                return (
                    None,
                    "info:official_api_fallback: product_id not in authenticated Yandex Market business catalog; read via SSR",
                )
            raise NotFoundError(
                f"product_id {pid} was not found in Yandex Market business {business_id} offer-mappings",
                provider="yandex",
            )
        offer = _as_dict(matched.get("offer"))
        mapping = _as_dict(matched.get("mapping"))
        model_id, sku_id, offer_id = _mapping_ids(matched)
        price_rub, old_rub, currency = _extract_prices(offer)
        reviews: list[YandexReview] = []
        warnings: list[str] = [_SCOPE_NOTE]
        if truncated:
            warnings.append(
                f"info:official_api_partial_catalog: scanned first {_MAX_OFFER_PAGES} pages of offer-mappings"
            )
        if include_reviews:
            if model_id.isdigit() and int(model_id) > 0:
                reviews, rev_note = await _fetch_feedbacks(
                    settings, api_key, business_id, int(model_id), proxy=proxy, client=client
                )
                if rev_note:
                    warnings.append(rev_note)
            else:
                warnings.append(
                    "info:official_api_reviews_unavailable: offer mapping has no numeric marketModelId for goods-feedback"
                )
        title = str(offer.get("name") or mapping.get("marketModelName") or offer_id)
        warnings.extend(R.validate_offer({"title": title, "price_rub": price_rub}, require_title=True))
        discount_pct = (
            round((1.0 - price_rub / old_rub) * 100)
            if (price_rub is not None and old_rub is not None and old_rub > price_rub)
            else None
        )
        log_event("[M-YANDEX-OFFICIAL][BLOCK_PUBLIC_ADAPTERS] yandex_card.done", level=logging.DEBUG, pid=pid)
        return (
            YandexCardResponse(
                product_id=model_id or pid,
                sku_id=sku_id or offer_id,
                title=title,
                brand=str(offer.get("vendor") or ""),
                seller="",
                description=str(offer.get("description") or "")[:2000],
                image=_first_picture(offer),
                price_rub=price_rub,
                price_with_plus=None,
                price_before_discount_rub=old_rub,
                discount_percent=discount_pct,
                currency=currency,
                offers_count=None,
                rating=None,
                rating_count=None,
                review_count=None,
                rating_stars={},
                reviews=reviews,
                url=ssr.card_url(model_id or pid),
                meta=MetaOut(
                    source="yandex_card",
                    healthy=not R.health_warnings(warnings),
                    warnings=warnings,
                    extraction="official_api",
                    source_tier="official_api",
                ),
            ),
            None,
        )
    except ConnectorError as exc:
        raise_tool_error(exc)


async def try_search(
    settings: YandexSettings,
    query: str,
    page: int,
    limit: int,
    *,
    proxy: str | None,
) -> tuple[YandexSearchResponse | None, str | None]:
    """Handle yandex_search routing: public SSR in auto mode, business catalog filter in official mode."""
    try:
        mode, api_key = _resolve(settings)
        if not should_use_official(mode, bool(api_key), provider="yandex", env_hint=_ENV_HINT):
            return None, None
        if mode == "auto":
            return (
                None,
                "info:official_api_unsupported: Yandex Market Partner API lists only the authenticated business "
                "catalog, not public marketplace search; used public SSR search",
            )
        client = _build_client(timeout_s=settings.timeout, proxy=proxy)
        business_id = await _resolve_business_id(settings, api_key, proxy=proxy, client=client)
        mappings, truncated = await _fetch_offer_mappings(settings, api_key, business_id, proxy=proxy, client=client)
        needle = query.strip().casefold()
        products: list[YandexProduct] = []
        for entry in mappings:
            offer = _as_dict(entry.get("offer"))
            mapping = _as_dict(entry.get("mapping"))
            title = str(offer.get("name") or mapping.get("marketModelName") or "")
            brand = str(offer.get("vendor") or "")
            model_id, sku_id, offer_id = _mapping_ids(entry)
            haystack = f"{title} {brand} {offer_id}".casefold()
            if needle and needle not in haystack:
                continue
            price_rub, old_rub, currency = _extract_prices(offer)
            pid = model_id or sku_id or offer_id
            products.append(
                YandexProduct(
                    product_id=pid,
                    sku_id=sku_id or offer_id,
                    title=title,
                    brand=brand,
                    seller="",
                    price_rub=price_rub,
                    price_with_plus=None,
                    price_old_rub=old_rub,
                    currency=currency,
                    rating=None,
                    rating_count=None,
                    in_stock=None,
                    is_express=False,
                    url=ssr.card_url(pid) if pid.isdigit() else "",
                    image=_first_picture(offer),
                )
            )
        start = (page - 1) * limit
        page_items = products[start : start + limit]
        warnings = R.validate_items([p.model_dump() for p in page_items], require_title=True) if page_items else []
        warnings.append(
            "info:official_api_seller_catalog_only: Yandex Market Partner API searched only the authenticated "
            "business's own offers, not public Yandex Market"
        )
        if truncated:
            warnings.append(
                f"info:official_api_partial_catalog: scanned first {_MAX_OFFER_PAGES} pages of offer-mappings; "
                "total_available reflects only scanned pages"
            )
        return (
            YandexSearchResponse(
                query=query,
                page=page,
                page_count=max(1, (len(products) + limit - 1) // limit) if products else 1,
                total_available=None if truncated else len(products),
                has_next_page=(start + len(page_items)) < len(products),
                returned=len(page_items),
                items=page_items,
                meta=MetaOut(
                    source="yandex_search",
                    healthy=not R.health_warnings(warnings),
                    warnings=warnings,
                    extraction="official_api",
                    source_tier="official_api",
                ),
            ),
            None,
        )
    except ConnectorError as exc:
        raise_tool_error(exc)


# END_BLOCK_PUBLIC_ADAPTERS
