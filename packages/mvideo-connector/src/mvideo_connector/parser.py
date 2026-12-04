"""Pure parsing and normalization logic for M.Video BFF JSON payloads.

No network, no asyncio, no FastMCP — every function here is pure and tested
offline against real captured BFF fixtures.
"""
# START_MODULE_CONTRACT
# PURPOSE: Parse M.Video BFF search, details, prices and card JSON into typed models.
# SCOPE: Strict URL/id shape validation, regular-vs-bonus price discipline, spec flattening; pure offline logic.
# DEPENDS: mcp_core.kit,resilience; mvideo_connector.models_output; stdlib re,typing.
# LINKS: M-MVIDEO; M-MVIDEO-PARSER; M-RESILIENCE; M-KIT; R-NO-FABRICATION; R-INPUT-TRUST; R-OUTPUT-PAGE-URLS.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# extract_product_id: Validate a bare numeric SKU or host-checked mvideo.ru product URL.
# normalize_image_url: Resolve M.Video relative media paths onto img.mvideo.ru.
# canonical_product_url: Build and host-check the canonical product page URL.
# parse_search_ids: Extract validated product ids and total match count from v2/search.
# parse_prices_map: Parse BFF materialPrices keeping M.Club bonuses separate from regular price_rub.
# parse_search_items: Join product-details/list rows with parsed prices in search order.
# parse_product_card: Build MvideoCardResponse plus semantic warnings from product-details and prices.
# END_MODULE_MAP

from __future__ import annotations

import re
from typing import Any

from mcp_core import resilience as R
from mcp_core.kit import host_checked_id, page_link, url_on_hosts

from mvideo_connector.models_output import MvideoCardResponse, MvideoSearchItemOut

IMAGE_BASE = "https://img.mvideo.ru"
IMAGE_HOSTS: tuple[str, ...] = ("img.mvideo.ru", "static.mvideo.ru", "mcdn.mvideo.ru")

# Numeric SKU id (5..12 digits). Appears either bare ("400839571"), at
# /products/400839571, or as the trailing segment of /products/<slug>-400839571.
_BARE_ID_RE = re.compile(r"^\d{5,12}$")
_PATH_ID_RE = re.compile(r"^/products/(?:[A-Za-z0-9_-]+-)?(\d{5,12})(?:/.*)?$")
_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,180}$")


# START_BLOCK_URL_AND_ID
def extract_product_id(raw: str, *, hosts: tuple[str, ...]) -> str | None:
    """Pull a numeric SKU out of an mvideo.ru product URL or bare digit id.

    Host-checked via ``mcp_core.kit.host_checked_id`` so an off-host URL or path
    traversal string is rejected before any upstream request is constructed.
    """
    return host_checked_id(raw, hosts=hosts, path_re=_PATH_ID_RE, bare_re=_BARE_ID_RE)


def normalize_image_url(raw: Any) -> str:
    """Resolve a relative M.Video media path onto ``img.mvideo.ru`` or keep an allowlisted HTTPS image URL."""
    if not isinstance(raw, str):
        return ""
    value = raw.strip()
    if not value or "\\" in value or ".." in value:
        return ""
    if value.startswith("https://"):
        return value if url_on_hosts(value, IMAGE_HOSTS) else ""
    if value.startswith("//"):
        candidate = "https:" + value
        return candidate if url_on_hosts(candidate, IMAGE_HOSTS) else ""
    if value.startswith("/"):
        return f"{IMAGE_BASE}{value}"
    if re.fullmatch(r"[A-Za-z0-9_./-]+", value):
        return f"{IMAGE_BASE}/{value}"
    return ""


def canonical_product_url(product_id: str, name_translit: Any, *, site_base: str, hosts: tuple[str, ...]) -> str:
    """Build a canonical product URL on ``mvideo.ru`` and pass it through ``page_link``."""
    slug = str(name_translit).strip() if isinstance(name_translit, str) else ""
    path = f"/products/{slug}-{product_id}" if slug and _SLUG_RE.fullmatch(slug) else f"/products/{product_id}"
    return page_link(path, site_base, hosts)


# END_BLOCK_URL_AND_ID


# START_BLOCK_HELPERS
def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _parse_rating(raw: Any) -> tuple[float | None, int | None]:
    """Read star rating and count; treat zero-star / zero-count placeholders as unrated (None)."""
    node = _as_dict(raw)
    count = R.coerce_int(node.get("count"))
    if count is not None and count < 0:
        count = None
    star_raw = node.get("star")
    star = R.coerce_rating(star_raw)
    # Upstream sends star=0, count=0 for unrated items — never publish a fake 0.0 rating.
    if star is not None and star <= 0:
        star = None
    if count == 0 and star is None:
        count = 0
    return star, count


def _parse_status_flags(raw: Any) -> tuple[bool | None, bool | None, bool | None, bool | None]:
    """Return ``(is_available, is_showcase, available_only_in_store, is_prepayment)``."""
    status = _as_dict(raw)
    sold_out = status.get("soldOut")
    is_available = (not sold_out) if isinstance(sold_out, bool) else None
    is_showcase = status.get("showCase") if isinstance(status.get("showCase"), bool) else None
    store_only = (
        status.get("availableOnlyInRetailStore") if isinstance(status.get("availableOnlyInRetailStore"), bool) else None
    )
    prepay = status.get("isPrepayment") if isinstance(status.get("isPrepayment"), bool) else None
    return is_available, is_showcase, store_only, prepay


def _parse_seller_name(raw: Any) -> str:
    node = _as_dict(raw)
    return R.flatten_text(node.get("name")) or ""


def _discount_percent(price_rub: float | None, old_price_rub: float | None) -> int | None:
    if price_rub is None or old_price_rub is None or old_price_rub <= price_rub:
        return None
    pct = round((old_price_rub - price_rub) / old_price_rub * 100)
    return pct if 1 <= pct <= 99 else None


def _extract_key_properties(raw: Any, *, max_items: int = 20) -> dict[str, str]:
    """Flatten ``properties.key[].properties[]`` into ``name -> value [measure]``."""
    props_root = _as_dict(raw)
    groups = _as_list(props_root.get("key"))
    out: dict[str, str] = {}
    for group in groups:
        if not isinstance(group, dict):
            continue
        for entry in _as_list(group.get("properties")):
            if not isinstance(entry, dict):
                continue
            name = R.flatten_text(entry.get("name"))
            value = R.flatten_text(entry.get("value"))
            if not name or not value:
                continue
            measure = R.flatten_text(entry.get("measure"))
            out[name] = f"{value} {measure}".strip() if measure else value
            if len(out) >= max_items:
                return out
    return out


# END_BLOCK_HELPERS


# START_BLOCK_PARSERS
# START_CONTRACT: parse_search_ids
# PURPOSE: Extract validated numeric product ids and total count from /bff/products/v2/search.
# INPUTS: Decoded JSON payload from M.Video BFF search and requested pagination offset.
# OUTPUTS: (status, product_ids, total_available) where status is 'ok', 'empty', or 'drift'.
# SIDE_EFFECTS: None (pure).
# END_CONTRACT: parse_search_ids
def parse_search_ids(payload: Any, *, offset: int = 0) -> tuple[str, list[str], int | None]:
    """Validate and extract product ids from ``/bff/products/v2/search``."""
    if not isinstance(payload, dict) or payload.get("success") is not True:
        return "drift", [], None
    body = payload.get("body")
    if not isinstance(body, dict) or "products" not in body:
        return "drift", [], None
    raw_products = body.get("products")
    if not isinstance(raw_products, list):
        return "drift", [], None
    total = R.coerce_int(body.get("total"))
    pids = [str(item).strip() for item in raw_products if _BARE_ID_RE.fullmatch(str(item).strip())]
    if not pids:
        if len(raw_products) == 0 and (total == 0 or total is None or (total > 0 and offset >= total)):
            return "empty", [], 0 if total == 0 else total
        return "drift", [], total
    return "ok", pids, total


# START_CONTRACT: parse_prices_map
# PURPOSE: Parse /bff/products/prices keeping regular salePrice strictly separate from M.Club bonuses.
# INPUTS: Decoded JSON payload from M.Video BFF prices.
# OUTPUTS: Mapping product_id -> {price_rub, old_price_rub, discount_percent, bonus_rubles, personal_price_applied}.
# SIDE_EFFECTS: None (pure).
# END_CONTRACT: parse_prices_map
def parse_prices_map(payload: Any) -> dict[str, dict[str, Any]]:
    """Extract per-product prices from ``/bff/products/prices`` without mixing bonuses or zeros."""
    if not isinstance(payload, dict) or payload.get("success") is not True:
        return {}
    body = _as_dict(payload.get("body"))
    entries = _as_list(body.get("materialPrices"))
    out: dict[str, dict[str, Any]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        pid = str(entry.get("productId") or "").strip()
        if not _BARE_ID_RE.fullmatch(pid):
            continue
        price_node = _as_dict(entry.get("price"))
        personal_applied = price_node.get("applyPersonalPrice") is True
        sale_price = R.coerce_price(price_node.get("salePrice"))
        base_price = R.coerce_price(price_node.get("basePrice"))
        # Regular price: salePrice when present (anonymous BFF applies public promo pricing);
        # fall back to basePrice only when salePrice is absent. Never subtract bonusRubles.
        price_rub = sale_price if sale_price is not None else base_price
        old_price_rub = (
            base_price if (price_rub is not None and base_price is not None and base_price > price_rub) else None
        )
        bonus_node = _as_dict(entry.get("bonusRubles"))
        raw_bonus = R.coerce_int(bonus_node.get("total"))
        bonus_rubles = raw_bonus if (raw_bonus is not None and raw_bonus > 0) else None
        out[pid] = {
            "price_rub": price_rub,
            "old_price_rub": old_price_rub,
            "discount_percent": _discount_percent(price_rub, old_price_rub),
            "bonus_rubles": bonus_rubles,
            "personal_price_applied": personal_applied,
        }
    return out


def parse_search_items(
    ordered_ids: list[str],
    details_payload: Any,
    prices_map: dict[str, dict[str, Any]],
    *,
    site_base: str,
    hosts: tuple[str, ...],
) -> tuple[list[MvideoSearchItemOut], list[str]]:
    """Join ``/bff/product-details/list`` and ``prices_map`` in upstream search order."""
    if not isinstance(details_payload, dict) or details_payload.get("success") is not True:
        return [], []
    body = _as_dict(details_payload.get("body"))
    raw_products = _as_list(body.get("products"))
    by_id: dict[str, dict[str, Any]] = {}
    for row in raw_products:
        if isinstance(row, dict):
            pid = str(row.get("productId") or "").strip()
            if pid:
                by_id[pid] = row

    items: list[MvideoSearchItemOut] = []
    warnings: list[str] = []
    personal_count = 0
    for pid in ordered_ids:
        row = by_id.get(pid)
        if row is None:
            continue
        pinfo = prices_map.get(pid) or {}
        if pinfo.get("personal_price_applied"):
            personal_count += 1
        rating, review_count = _parse_rating(row.get("rating"))
        is_available, is_showcase, store_only, _prepay = _parse_status_flags(row.get("status"))
        items.append(
            MvideoSearchItemOut(
                product_id=pid,
                title=R.flatten_text(row.get("name")) or "",
                brand=R.flatten_text(row.get("brandName")) or "",
                seller=_parse_seller_name(row.get("supplier")),
                price_rub=pinfo.get("price_rub"),
                old_price_rub=pinfo.get("old_price_rub"),
                discount_percent=pinfo.get("discount_percent"),
                bonus_rubles=pinfo.get("bonus_rubles"),
                rating=rating,
                review_count=review_count,
                is_available=is_available,
                is_showcase=is_showcase,
                available_only_in_store=store_only,
                url=canonical_product_url(pid, row.get("nameTranslit"), site_base=site_base, hosts=hosts),
                image_url=normalize_image_url(row.get("image")),
            )
        )
    if personal_count:
        warnings.append(f"personal_price_applied: {personal_count} item(s) carried applyPersonalPrice=true")
    return items, warnings


def parse_product_card(
    detail_payload: Any,
    prices_map: dict[str, dict[str, Any]],
    *,
    requested_id: str,
    site_base: str,
    hosts: tuple[str, ...],
) -> tuple[MvideoCardResponse | None, list[str]]:
    """Parse ``/bff/product-details`` + price info into ``MvideoCardResponse`` and extra warnings."""
    if not isinstance(detail_payload, dict) or detail_payload.get("success") is not True:
        return None, []
    body = detail_payload.get("body")
    if not isinstance(body, dict) or not body:
        return None, []
    pid = str(body.get("productId") or requested_id).strip()
    if not _BARE_ID_RE.fullmatch(pid):
        pid = requested_id
    title = R.flatten_text(body.get("name")) or ""
    pinfo = prices_map.get(pid) or prices_map.get(requested_id) or {}
    if not title and pinfo.get("price_rub") is None:
        return None, []

    rating, review_count = _parse_rating(body.get("rating"))
    is_available, is_showcase, store_only, is_prepayment = _parse_status_flags(body.get("status"))
    category = R.flatten_text(_as_dict(body.get("category")).get("name")) or ""
    used_type = R.flatten_text(body.get("usedProductType")) or ""

    warnings: list[str] = []
    if is_showcase is True:
        warnings.append("showcase_unit: upstream flags status.showCase=true (display/floor sample)")
    if used_type:
        warnings.append(f"used_product: upstream reports usedProductType={used_type!r}")
    if pinfo.get("personal_price_applied"):
        warnings.append("personal_price_applied: upstream flagged applyPersonalPrice=true")

    card = MvideoCardResponse(
        product_id=pid,
        title=title,
        brand=R.flatten_text(body.get("brandName")) or "",
        model_name=R.flatten_text(body.get("modelName")) or "",
        category=category,
        seller=_parse_seller_name(body.get("supplier")),
        description=R.flatten_text(body.get("description")) or "",
        price_rub=pinfo.get("price_rub"),
        old_price_rub=pinfo.get("old_price_rub"),
        discount_percent=pinfo.get("discount_percent"),
        bonus_rubles=pinfo.get("bonus_rubles"),
        rating=rating,
        review_count=review_count,
        is_available=is_available,
        is_showcase=is_showcase,
        available_only_in_store=store_only,
        is_prepayment=is_prepayment,
        used_product_type=used_type,
        properties=_extract_key_properties(body.get("properties")),
        url=canonical_product_url(pid, body.get("nameTranslit"), site_base=site_base, hosts=hosts),
        image_url=normalize_image_url(body.get("image")),
    )
    return card, warnings


# END_BLOCK_PARSERS
