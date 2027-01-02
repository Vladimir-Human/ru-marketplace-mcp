"""Pure React Router v7 turbo-stream decoder and Eldorado payload parsers.

No network, no asyncio, no FastMCP — every function here is pure and tested
offline against real captured ``.data`` single-fetch fixtures.
"""
# START_MODULE_CONTRACT
# PURPOSE: Decode Eldorado React Router v7 turbo-stream responses and map search/card data into typed models.
# SCOPE: Bounded-depth cycle-safe decoding, strict URL/id validation, regular-vs-bonus price rules, PII stripping.
# DEPENDS: mcp_core.kit,resilience; eldorado_connector.models_output; stdlib json,re,typing.
# LINKS: M-ELDORADO; M-ELDORADO-PARSER; M-RESILIENCE; M-KIT; R-NO-FABRICATION; R-NO-PERSONAL-DATA; R-INPUT-TRUST; R-OUTPUT-PAGE-URLS.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# extract_product_id: Validate a bare numeric SKU or host-checked eldorado.ru /products/<id> URL.
# normalize_image_url: Allow only HTTPS image URLs on Eldorado/M.Video CDN hosts.
# decode_turbo_stream: Bounded, cycle-safe decoder for React Router v7 .data and SSR streamController payloads.
# parse_search_payload: Parse decoded search route into status, total, items and raw chunk for shape checking.
# parse_card_payload: Require an independent matching SKU before exposing the decoded card.
# END_MODULE_MAP

from __future__ import annotations

import json
import re
from typing import Any

from mcp_core import resilience as R
from mcp_core.kit import host_checked_id, page_link, url_on_hosts

from eldorado_connector.models_output import EldoradoCardResponse, EldoradoReview, EldoradoSearchItemOut

IMAGE_HOSTS: tuple[str, ...] = (
    "mcdn.mvideo.ru",
    "img.mvideo.ru",
    "static.mvideo.ru",
    "static.eldorado.ru",
    "img.eldorado.ru",
    "www.eldorado.ru",
)

_BARE_ID_RE = re.compile(r"^\d{5,12}$")
_PATH_ID_RE = re.compile(r"^/products/(\d{5,12})(?:/.*)?$")
_STREAM_ENQUEUE_RE = re.compile(r'streamController\.enqueue\("((?:\\.|[^"\\])*)"\);', re.S)
_MAX_DECODE_DEPTH = 48
_MAX_STREAM_NODES = 100_000


# START_BLOCK_URL_AND_ID
def extract_product_id(raw: str, *, hosts: tuple[str, ...]) -> str | None:
    """Extract a numeric SKU id from an ``eldorado.ru/products/<id>`` URL or bare digit id."""
    return host_checked_id(raw, hosts=hosts, path_re=_PATH_ID_RE, bare_re=_BARE_ID_RE)


def normalize_image_url(raw: Any) -> str:
    """Keep only allowlisted HTTPS product image URLs on M.Video/Eldorado CDN hosts."""
    if not isinstance(raw, str):
        return ""
    value = raw.strip()
    if not value or "\\" in value or ".." in value:
        return ""
    if value.startswith("//"):
        value = "https:" + value
    return value if value.startswith("https://") and url_on_hosts(value, IMAGE_HOSTS) else ""


# END_BLOCK_URL_AND_ID


# START_BLOCK_TURBO_STREAM
# START_CONTRACT: decode_turbo_stream
# PURPOSE: Decode React Router v7 turbo-stream JSON arrays (from .data or HTML enqueue) safely.
# INPUTS: Raw response text (JSON array or SSR HTML containing streamController.enqueue).
# OUTPUTS: (decoded_root, extraction_mode) where extraction_mode is 'single_fetch' or 'ssr_html', or (None, '').
# SIDE_EFFECTS: None (pure; bounded depth and node count against malicious/corrupt payloads).
# END_CONTRACT: decode_turbo_stream
def decode_turbo_stream(raw_text: str) -> tuple[Any, str]:
    """Decode a React Router v7 turbo-stream payload with depth and cycle guards."""
    text = raw_text.strip()
    if not text:
        return None, ""
    mode = "single_fetch"
    if not text.startswith("["):
        match = _STREAM_ENQUEUE_RE.search(text)
        if not match:
            return None, ""
        try:
            text = json.loads('"' + match.group(1) + '"')
        except json.JSONDecodeError:
            return None, ""
        mode = "ssr_html"

    try:
        arr = json.loads(text)
    except json.JSONDecodeError:
        return None, ""
    if not isinstance(arr, list) or not arr or len(arr) > _MAX_STREAM_NODES:
        return None, ""

    cache: dict[int, Any] = {}
    visiting: set[int] = set()

    def resolve(idx: int, depth: int) -> Any:
        if idx < 0 or idx >= len(arr) or depth > _MAX_DECODE_DEPTH:
            return None
        if idx in cache:
            return cache[idx]
        if idx in visiting:
            return None
        val = arr[idx]
        if isinstance(val, list):
            if val and val[0] == "D" and len(val) >= 2:
                return val[1]
            if val and val[0] == "ErrorResponse":
                return {
                    "__error_response__": True,
                    "statusText": resolve(val[1], depth + 1) if len(val) > 1 and isinstance(val[1], int) else None,
                    "status": resolve(val[2], depth + 1) if len(val) > 2 and isinstance(val[2], int) else None,
                    "data": resolve(val[3], depth + 1) if len(val) > 3 and isinstance(val[3], int) else None,
                }
            visiting.add(idx)
            out_list: list[Any] = []
            cache[idx] = out_list
            for item in val:
                out_list.append(resolve(item, depth + 1) if isinstance(item, int) else item)
            visiting.discard(idx)
            return out_list
        if isinstance(val, dict):
            visiting.add(idx)
            out_dict: dict[str, Any] = {}
            cache[idx] = out_dict
            for k, v in val.items():
                if k.startswith("_") and k[1:].isdigit():
                    key_obj = resolve(int(k[1:]), depth + 1)
                    key_str = str(key_obj) if key_obj is not None else k
                    out_dict[key_str] = resolve(v, depth + 1) if isinstance(v, int) else v
                else:
                    out_dict[k] = resolve(v, depth + 1) if isinstance(v, int) else v
            visiting.discard(idx)
            return out_dict
        return val

    return resolve(0, 0), mode


# END_BLOCK_TURBO_STREAM


# START_BLOCK_HELPERS
def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _route_payload(decoded: Any, route_key: str) -> dict[str, Any] | None:
    """Locate a route entry in either single-fetch ``{route: {data|error}}`` or SSR ``{loaderData: {route: ...}}``."""
    root = _as_dict(decoded)
    if not root:
        return None
    if route_key in root and isinstance(root[route_key], dict):
        return root[route_key]
    loader_data = _as_dict(root.get("loaderData"))
    if route_key in loader_data and isinstance(loader_data[route_key], dict):
        return {"data": loader_data[route_key]}
    return None


def _parse_rating_positive(raw_rating: Any, raw_count: Any) -> tuple[float | None, int | None]:
    """Normalize star rating and review count; treat 0 rating on unrated items as None (never 0.0)."""
    count = R.coerce_int(raw_count)
    if count is not None and count < 0:
        count = None
    rating = R.coerce_rating(raw_rating)
    if rating is not None and rating <= 0:
        rating = None
    return rating, count


def _parse_old_price(price_rub: float | None, *candidates: Any) -> float | None:
    for cand in candidates:
        parsed = R.coerce_price(cand)
        if parsed is not None:
            if price_rub is not None and parsed > price_rub:
                return parsed
            return None
    return None


def _parse_discount(price_rub: float | None, old_price_rub: float | None, raw_pct: Any) -> int | None:
    if price_rub is None or old_price_rub is None or old_price_rub <= price_rub:
        return None
    pct = R.coerce_int(raw_pct)
    if pct is not None and 1 <= pct <= 99:
        return pct
    computed = round((old_price_rub - price_rub) / old_price_rub * 100)
    return computed if 1 <= computed <= 99 else None


def _parse_bonus(raw: Any) -> int | None:
    val = R.coerce_int(raw)
    return val if (val is not None and val > 0) else None


def _parse_rating_stars(raw: Any) -> dict[int, int]:
    node = _as_dict(raw)
    out: dict[int, int] = {}
    for star in range(1, 6):
        val = R.coerce_int(R.first_present(node, f"rating{star}", f"rating_{star}", default=None))
        if val is not None and val >= 0:
            out[star] = val
    return out


def _parse_reviews(raw_list: Any, *, max_reviews: int = 20) -> list[EldoradoReview]:
    """Extract buyer reviews with ZERO author names or user ids (R-NO-PERSONAL-DATA)."""
    out: list[EldoradoReview] = []
    for entry in _as_list(raw_list):
        if not isinstance(entry, dict):
            continue
        rating = R.coerce_int(entry.get("rating"))
        if rating is not None and not (1 <= rating <= 5):
            rating = None
        comment = R.flatten_text(R.first_present(entry, "comment", "text", default="")) or ""
        pros = R.flatten_text(entry.get("advantages")) or ""
        cons = R.flatten_text(entry.get("disadvantages")) or ""
        date = R.flatten_text(R.first_present(entry, "createdAt", "date", "created_at", default="")) or ""
        votes_up = R.coerce_int(R.first_present(entry, "likesCount", "likes_count", default=0)) or 0
        votes_down = R.coerce_int(R.first_present(entry, "dislikesCount", "dislikes_count", default=0)) or 0
        if not (comment or pros or cons or rating is not None):
            continue
        out.append(
            EldoradoReview(
                rating=rating,
                date=date,
                pros=pros,
                cons=cons,
                comment=comment,
                votes_up=max(0, votes_up),
                votes_down=max(0, votes_down),
            )
        )
        if len(out) >= max_reviews:
            break
    return out


def _parse_specs(raw_specs: Any, *, max_items: int = 25) -> dict[str, str]:
    out: dict[str, str] = {}
    for group in _as_list(raw_specs):
        if not isinstance(group, dict):
            continue
        for item in _as_list(group.get("items")):
            if not isinstance(item, dict):
                continue
            label = R.flatten_text(item.get("label"))
            value = R.flatten_text(item.get("value"))
            if label and value:
                out[label] = value
                if len(out) >= max_items:
                    return out
    return out


# END_BLOCK_HELPERS


# START_BLOCK_PARSERS
def parse_search_payload(
    raw_text: str,
    *,
    site_base: str,
    hosts: tuple[str, ...],
    limit: int = 60,
) -> dict[str, Any]:
    """Decode and map an Eldorado ``/search.data`` or SSR HTML search response."""
    decoded, mode = decode_turbo_stream(raw_text)
    if decoded is None:
        return {"status": "drift", "extraction": mode, "items": [], "total": None, "chunk": {}}
    route = _route_payload(decoded, "ui/pages/Search/Search")
    if route is None:
        return {"status": "drift", "extraction": mode, "items": [], "total": None, "chunk": {}}
    data = _as_dict(route.get("data"))
    chunk = data.get("initialListingChunk")
    if not isinstance(chunk, dict) or not isinstance(chunk.get("items"), list):
        return {"status": "drift", "extraction": mode, "items": [], "total": None, "chunk": {}}

    total = R.coerce_int(chunk.get("total"))
    raw_items = chunk["items"]
    if not raw_items:
        return {
            "status": "empty",
            "extraction": mode,
            "items": [],
            "total": 0 if total is None else total,
            "chunk": {"total": total, "items": []},
        }

    items: list[EldoradoSearchItemOut] = []
    for row in raw_items[:limit]:
        if not isinstance(row, dict):
            continue
        sku_raw = str(row.get("skuId") or "").strip()
        if not _BARE_ID_RE.fullmatch(sku_raw):
            continue
        price_rub = R.coerce_price(row.get("customerPrice"))
        if price_rub is None:
            price_rub = R.coerce_price(row.get("priceLabel"))
        old_price_rub = _parse_old_price(price_rub, row.get("priceOldLabel"))
        discount_pct = _parse_discount(price_rub, old_price_rub, row.get("discountPercent"))
        rating, review_count = _parse_rating_positive(row.get("rating"), row.get("reviewsCount"))
        max_qty = R.coerce_int(row.get("maxQuantity"))
        is_avail = (max_qty > 0) if max_qty is not None else None
        thumb = _as_dict(row.get("thumbnail"))
        img = normalize_image_url(thumb.get("url"))
        if not img:
            imgs = _as_list(row.get("images"))
            img = normalize_image_url(imgs[0]) if imgs else ""
        items.append(
            EldoradoSearchItemOut(
                product_id=sku_raw,
                title=R.flatten_text(row.get("title")) or "",
                price_rub=price_rub,
                old_price_rub=old_price_rub,
                discount_percent=discount_pct,
                bonus_rubles=_parse_bonus(row.get("bonus")),
                rating=rating,
                review_count=review_count,
                is_available=is_avail,
                max_quantity=max_qty,
                is_last_chance=row.get("isLastChance") if isinstance(row.get("isLastChance"), bool) else None,
                url=page_link(f"/products/{sku_raw}", site_base, hosts),
                image_url=img,
            )
        )

    if not items:
        return {"status": "drift", "extraction": mode, "items": [], "total": total, "chunk": {}}
    return {
        "status": "ok",
        "extraction": mode,
        "items": items,
        "total": total,
        "chunk": {"total": total, "items": raw_items},
    }


def parse_card_payload(
    raw_text: str,
    *,
    requested_id: str | None,
    site_base: str,
    hosts: tuple[str, ...],
) -> dict[str, Any]:
    """Require the returned SKU. Only a route-shape probe has no offer to match."""
    decoded, mode = decode_turbo_stream(raw_text)
    if decoded is None:
        return {"status": "drift", "extraction": mode, "card": None, "route_shape": {}}
    route = _route_payload(decoded, "ui/pages/ProductPage/ProductPage")
    if route is None:
        return {"status": "drift", "extraction": mode, "card": None, "route_shape": {}}
    err = _as_dict(route.get("error"))
    if err.get("__error_response__") and err.get("status") == 404:
        return {"status": "not_found", "extraction": mode, "card": None, "route_shape": {}}

    data = _as_dict(route.get("data"))
    product = _as_dict(data.get("product"))
    summary = _as_dict(data.get("summary"))
    price_block = _as_dict(data.get("priceBlock"))
    seller_node = _as_dict(data.get("seller"))
    sticky = _as_dict(data.get("stickyHeader"))
    reviews_block = _as_dict(data.get("reviewsBlock"))

    sku_str = str(product.get("sku_id") or "").strip()
    if not _BARE_ID_RE.fullmatch(sku_str) or (requested_id is not None and sku_str != requested_id):
        return {"status": "drift", "extraction": mode, "card": None, "route_shape": {}}

    title = (
        R.flatten_text(product.get("name"))
        or R.flatten_text(summary.get("name"))
        or R.flatten_text(sticky.get("name"))
        or ""
    )
    price_rub = R.coerce_price(product.get("customer_price"))
    if price_rub is None:
        price_rub = R.coerce_price(price_block.get("priceLabel"))
    if not title and price_rub is None:
        return {"status": "drift", "extraction": mode, "card": None, "route_shape": {}}

    old_price_rub = _parse_old_price(price_rub, product.get("base_price"), price_block.get("priceOldLabel"))
    discount_pct = _parse_discount(
        price_rub,
        old_price_rub,
        R.first_present(product, "discount_percent", default=price_block.get("discountPercent")),
    )
    bonus_rubles = _parse_bonus(product.get("mpoints"))

    is_oos = summary.get("isOutOfStock")
    stock_qty = R.coerce_int(R.first_present(summary, "leftoversQuantity", default=product.get("leftovers_quantity")))
    if isinstance(is_oos, bool):
        is_available: bool | None = not is_oos
    elif stock_qty is not None:
        is_available = stock_qty > 0
    else:
        is_available = None

    rating, review_count = _parse_rating_positive(
        R.first_present(sticky, "rating", default=product.get("rating")),
        R.first_present(product, "reviews_count", default=sticky.get("reviewsCount")),
    )
    prod_reviews = _as_dict(product.get("reviews"))
    rating_stars = _parse_rating_stars(reviews_block.get("ratingsStats") or prod_reviews.get("ratings_stats"))
    reviews = _parse_reviews(reviews_block.get("reviews") or prod_reviews.get("reviews"))

    desc = R.flatten_text(product.get("description")) or ""
    if desc == "-":
        desc = ""

    gallery = _as_list(data.get("gallery"))
    image_url = ""
    if gallery and isinstance(gallery[0], dict):
        image_url = normalize_image_url(gallery[0].get("src"))
    if not image_url:
        image_url = normalize_image_url(sticky.get("imageUrl"))

    card = EldoradoCardResponse(
        product_id=sku_str,
        title=title,
        brand=R.flatten_text(_as_dict(product.get("brand")).get("name")) or "",
        category=R.flatten_text(_as_dict(product.get("category")).get("name")) or "",
        seller=R.flatten_text(seller_node.get("name")) or "",
        description=desc,
        price_rub=price_rub,
        old_price_rub=old_price_rub,
        discount_percent=discount_pct,
        bonus_rubles=bonus_rubles,
        is_available=is_available,
        stock_quantity=stock_qty,
        rating=rating,
        review_count=review_count,
        rating_stars=rating_stars,
        reviews=reviews,
        specs=_parse_specs(data.get("specs")),
        url=page_link(f"/products/{sku_str}", site_base, hosts),
        image_url=image_url,
    )
    route_shape = {k: data[k] for k in ("priceBlock", "summary", "seller", "stickyHeader") if k in data}
    return {"status": "ok", "extraction": mode, "card": card, "route_shape": route_shape}


# END_BLOCK_PARSERS
