"""Pure JSON parser and normalizer for Magnit (magnit.ru) webgate v2 responses.

No network, no asyncio, no FastMCP — pure offline functions tested directly
against trimmed real captures from ``magnit.ru/webgate/v2/``.

Grocery data-truth invariants enforced here (verified live 2026-12-04):
  1. **Loyalty-card separation («По карте»):** Magnit's badge ``id="3"`` /
     ``text="По карте"`` explicitly states *"Скидка действует только для участников
     программы лояльности... Ищите в магазинах ценники «Цена по карте»"*. When
     this badge is present, upstream ``price`` (in integer kopecks) is placed in
     ``card_price_rub`` with ``price_kind="loyalty_card"``, and everyday
     ``price_rub`` stays ``None`` — ``promotion.oldPrice`` is never promoted into
     ``price_rub``.
  2. **Zero / missing / out-of-stock prices:** always ``None``, never ``0``.
  3. **Weighted produce:** ``weighted.isWeighted=true`` keeps ``unit`` equal to
     ``weighted.shelfLabel`` (e.g. ``"800г"``), ``weight_g`` equal to
     ``weighted.shelfWeight``, and exposes ``unit_price_rub`` + ``unit_price_label``
     (e.g. ``"1кг"``) so an 800g shelf step is never disguised as a 1 kg price.
"""
# START_MODULE_CONTRACT
# PURPOSE: Parse Magnit webgate v2 search and card JSON into normalized dicts with grocery price/weight truth.
# SCOPE: Host/ID/store-code validation, challenge detection, kopeck-to-RUB coercion, loyalty/weight/unit parsing.
# DEPENDS: stdlib math,re,typing; mcp_core.kit, mcp_core.resilience.
# LINKS: M-MAGNIT; M-MAGNIT-PARSER; M-RESILIENCE; M-KIT; R-NO-FABRICATION; R-INPUT-TRUST; R-OUTPUT-PAGE-URLS.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# extract_product_id: Validate a numeric Magnit goods ID or host-checked magnit.ru /product/<id> URL.
# validate_store_code: Strictly validate a numeric Magnit storeCode before putting it in a URL path.
# canonical_product_url: Build and host-check https://magnit.ru/product/<id>(-<seo_code>).
# normalize_image_url: Accept only allowlisted HTTPS Magnit media URLs.
# looks_like_challenge: Detect ServicePipe or WAF HTML challenge shells on non-JSON replies.
# parse_search: Parse POST /webgate/v2/goods/search JSON into normalized items and pagination.
# parse_card: Parse GET /webgate/v2/goods/{id}/stores/{storeCode} JSON into card detail and warnings.
# END_MODULE_MAP

from __future__ import annotations

import math
import re
from typing import Any

from mcp_core import resilience as R
from mcp_core.kit import host_checked_id, page_link, url_on_hosts

SITE_BASE = "https://magnit.ru"
ALLOWED_HOSTS: tuple[str, ...] = ("magnit.ru", "www.magnit.ru")
IMAGE_HOSTS: tuple[str, ...] = ("images-foodtech.magnit.ru", "magnit.ru", "www.magnit.ru", ".magnit.ru")

_BARE_ID_RE = re.compile(r"^\d{6,12}$")
_PATH_ID_RE = re.compile(r"^/product/(\d{6,12})(?:-[A-Za-z0-9_%\-]+)?/?$")
_SEO_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]{0,180}$")
_STORE_CODE_RE = re.compile(r"^\d{3,10}$")

# Single unambiguous package weight/volume token (e.g. "720г", "1.4кг", "930мл", "1.4л").
_MASS_RE = re.compile(r"(?<!\d)(\d+(?:[.,]\d+)?)\s*(кг|г|гр)(?![А-Яа-яA-Za-z])", re.IGNORECASE)
_VOL_RE = re.compile(r"(?<!\d)(\d+(?:[.,]\d+)?)\s*(мл|л)(?![А-Яа-яA-Za-z])", re.IGNORECASE)

_CHALLENGE_MARKERS: tuple[str, ...] = (
    "servicepipe.tech/loaders",
    "/exhkqyad",
    "/xpvnsulc/",
    "__qrator",
    "ddos-guard",
    "cf-browser-verification",
    "smartcaptcha",
)

_LOYALTY_BADGE_IDS: frozenset[str] = frozenset({"3"})
_LOYALTY_BADGE_TEXTS: frozenset[str] = frozenset({"по карте", "цена по карте"})


# START_BLOCK_VALIDATION_AND_URLS


def extract_product_id(raw: str) -> str | None:
    """Extract and validate a positive numeric Magnit product ID from bare digits or a magnit.ru URL."""
    pid = host_checked_id(raw, hosts=ALLOWED_HOSTS, path_re=_PATH_ID_RE, bare_re=_BARE_ID_RE)
    if not pid or set(pid) == {"0"}:
        return None
    return pid


def validate_store_code(raw: str) -> str | None:
    """Validate a numeric Magnit store code (3..10 digits, not all zeros)."""
    cleaned = (raw or "").strip()
    if not _STORE_CODE_RE.fullmatch(cleaned) or set(cleaned) == {"0"}:
        return None
    return cleaned


def canonical_product_url(product_id: str, seo_code: Any = "") -> str:
    """Build a host-checked canonical magnit.ru product page URL."""
    slug = str(seo_code).strip() if isinstance(seo_code, str) else ""
    path = f"/product/{product_id}-{slug}" if slug and _SEO_CODE_RE.fullmatch(slug) else f"/product/{product_id}"
    return page_link(path, SITE_BASE, ALLOWED_HOSTS)


def normalize_image_url(raw: Any) -> str:
    """Keep only allowlisted HTTPS Magnit product image URLs."""
    if not isinstance(raw, str):
        return ""
    value = raw.strip()
    if not value or "\\" in value or ".." in value:
        return ""
    if value.startswith("https://") and url_on_hosts(value, IMAGE_HOSTS):
        return value
    return ""


def looks_like_challenge(text: str) -> bool:
    """True when an upstream payload is a ServicePipe/WAF HTML challenge page rather than JSON."""
    sample = (text or "").lstrip()
    if not sample or sample.startswith("{") or sample.startswith("["):
        return False
    low = sample[:4096].lower()
    return any(marker in low for marker in _CHALLENGE_MARKERS)


# END_BLOCK_VALIDATION_AND_URLS
# START_BLOCK_NORMALIZATION_HELPERS


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _parse_kopecks(raw: Any) -> float | None:
    """Convert positive integer/numeric kopecks into roubles via coerce_price; <=0 or invalid -> None."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        if not math.isfinite(raw) or raw <= 0:
            return None
        return R.coerce_price(round(float(raw) / 100.0, 2))
    coerced = R.coerce_int(raw)
    if coerced is None or coerced <= 0:
        return None
    return R.coerce_price(round(coerced / 100.0, 2))


def _extract_badges(raw_badges: Any) -> tuple[list[str], bool]:
    """Return ``(badge_texts, is_loyalty_card_only)`` from upstream ``badges`` array."""
    texts: list[str] = []
    loyalty = False
    for entry in _as_list(raw_badges):
        if not isinstance(entry, dict):
            continue
        text = R.flatten_text(entry.get("text")) or ""
        if text and text not in texts:
            texts.append(text)
        badge_id = str(entry.get("id") or "").strip()
        if badge_id in _LOYALTY_BADGE_IDS or text.strip().lower() in _LOYALTY_BADGE_TEXTS:
            loyalty = True
    return texts, loyalty


def _extract_measure_from_title(title: str) -> tuple[int | None, int | None]:
    """Extract unambiguous single-pack ``(weight_g, volume_ml)`` from a product title."""
    mass_matches = _MASS_RE.findall(title)
    vol_matches = _VOL_RE.findall(title)
    weight_g: int | None = None
    volume_ml: int | None = None

    if len(mass_matches) == 1:
        num_str, unit = mass_matches[0]
        try:
            val = float(num_str.replace(",", "."))
            if math.isfinite(val) and val > 0:
                grams = round(val * 1000.0) if unit.lower() == "кг" else round(val)
                if 1 <= grams <= 100_000:
                    weight_g = grams
        except ValueError:
            pass

    if len(vol_matches) == 1:
        num_str, unit = vol_matches[0]
        try:
            val = float(num_str.replace(",", "."))
            if math.isfinite(val) and val > 0:
                ml = round(val * 1000.0) if unit.lower() == "л" else round(val)
                if 1 <= ml <= 100_000:
                    volume_ml = ml
        except ValueError:
            pass

    return weight_g, volume_ml


def _parse_rating(raw: Any) -> tuple[float | None, int | None, int | None]:
    """Return ``(rating, rating_count, review_count)`` with zero ratings mapped to None."""
    node = _as_dict(raw)
    rating = R.coerce_rating(node.get("rating"))
    if rating is not None and rating <= 0:
        rating = None
    scores = R.coerce_int(node.get("scoresCount"))
    if scores is not None and scores < 0:
        scores = None
    comments = R.coerce_int(node.get("commentsCount"))
    if comments is not None and comments < 0:
        comments = None
    return rating, scores, comments


def _parse_stock(raw_item: dict[str, Any]) -> tuple[bool | None, int | None]:
    """Derive ``(in_stock, quantity)`` from ``isMissing`` and ``quantity``."""
    is_missing = raw_item.get("isMissing")
    quantity = R.coerce_int(raw_item.get("quantity"))
    if quantity is not None and quantity < 0:
        quantity = None
    if is_missing is True:
        return False, quantity
    if quantity is not None:
        return quantity > 0, quantity
    if is_missing is False:
        return True, None
    return None, None


def _parse_pricing_and_weight(
    raw_item: dict[str, Any],
    *,
    title: str,
    in_stock: bool | None,
    is_loyalty_card: bool,
) -> dict[str, Any]:
    """Resolve regular vs loyalty-card prices, struck old price, and weighted/unit metadata."""
    promo = _as_dict(raw_item.get("promotion"))
    weighted = _as_dict(raw_item.get("weighted"))
    is_weighted = bool(weighted.get("isWeighted") is True)

    old_price_rub = _parse_kopecks(promo.get("oldPrice"))
    raw_disc = R.coerce_int(promo.get("discountPercent"))
    discount_percent = raw_disc if (raw_disc is not None and 1 <= raw_disc <= 99) else None

    if in_stock is False:
        raw_price: float | None = None
        unit_price_rub: float | None = None
    else:
        raw_price = _parse_kopecks(raw_item.get("price"))
        unit_price_rub = _parse_kopecks(weighted.get("unitPrice")) if is_weighted else None

    if raw_price is None:
        price_rub: float | None = None
        card_price_rub: float | None = None
        price_kind = ""
    elif is_loyalty_card:
        # Conditional 'По карте' price MUST NEVER populate everyday price_rub.
        price_rub = None
        card_price_rub = raw_price
        price_kind = "loyalty_card"
    else:
        price_rub = raw_price
        card_price_rub = None
        price_kind = "regular"

    if is_weighted:
        shelf_label = R.flatten_text(weighted.get("shelfLabel")) or "вес"
        unit = shelf_label
        shelf_weight = R.coerce_int(weighted.get("shelfWeight"))
        weight_g = shelf_weight if (shelf_weight is not None and shelf_weight > 0) else None
        volume_ml = None
        unit_price_label = R.flatten_text(weighted.get("unitLabel")) or ""
    else:
        unit = "шт"
        weight_g, volume_ml = _extract_measure_from_title(title)
        unit_price_label = ""

    return {
        "price_rub": price_rub,
        "card_price_rub": card_price_rub,
        "price_kind": price_kind,
        "old_price_rub": old_price_rub,
        "discount_percent": discount_percent,
        "is_weighted": is_weighted,
        "unit": unit,
        "weight_g": weight_g,
        "volume_ml": volume_ml,
        "unit_price_rub": unit_price_rub,
        "unit_price_label": unit_price_label,
    }


def _first_image(raw_gallery: Any) -> str:
    for entry in _as_list(raw_gallery):
        if isinstance(entry, dict):
            url = normalize_image_url(entry.get("url"))
            if url:
                return url
    return ""


# END_BLOCK_NORMALIZATION_HELPERS
# START_BLOCK_PUBLIC_PARSERS


def parse_search(payload: Any, *, store_code: str) -> dict[str, Any]:
    """Parse ``POST /webgate/v2/goods/search`` JSON into normalized item dicts and pagination."""
    if not isinstance(payload, dict):
        raise ValueError("magnit search payload is not a JSON object")
    raw_items = payload.get("items")
    if not isinstance(raw_items, list):
        raise ValueError("magnit search payload lacks an 'items' list")
    pagination = _as_dict(payload.get("pagination"))

    items: list[dict[str, Any]] = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        pid_raw = str(raw.get("id") or raw.get("productId") or "").strip()
        pid = extract_product_id(pid_raw) or ""
        title = R.flatten_text(raw.get("name")) or ""
        seo_code = str(raw.get("seoCode") or "").strip()
        badges, is_loyalty = _extract_badges(raw.get("badges"))
        in_stock, quantity = _parse_stock(raw)
        pricing = _parse_pricing_and_weight(
            raw,
            title=title,
            in_stock=in_stock,
            is_loyalty_card=is_loyalty,
        )
        rating, rating_count, review_count = _parse_rating(raw.get("ratings"))
        item_store = str(raw.get("storeCode") or store_code).strip()
        items.append(
            {
                "product_id": pid,
                "seo_code": seo_code,
                "title": title,
                **pricing,
                "in_stock": in_stock,
                "quantity": quantity,
                "rating": rating,
                "rating_count": rating_count,
                "review_count": review_count,
                "badges": badges,
                "store_code": item_store,
                "url": canonical_product_url(pid, seo_code) if pid else "",
                "image": _first_image(raw.get("gallery")),
            }
        )

    total = R.coerce_int(pagination.get("totalCount"))
    has_more = bool(pagination.get("hasMore") is True)
    next_offset = R.coerce_int(pagination.get("nextOffset")) if has_more else None
    corrected_term = R.flatten_text(payload.get("correctedTerm")) or ""
    return {
        "items": items,
        "total": total,
        "has_more": has_more,
        "next_offset": next_offset,
        "corrected_term": corrected_term,
        "warnings": [],
    }


def _parse_details_blocks(raw_details: Any) -> dict[str, Any]:
    """Extract description, composition, nutrition_per_100g, brand, manufacturer, characteristics, and kg weight."""
    description = ""
    composition = ""
    brand = ""
    manufacturer = ""
    weight_from_table_g: int | None = None
    nutrition: dict[str, str] = {}
    characteristics: dict[str, str] = {}

    for block in _as_list(raw_details):
        if not isinstance(block, dict):
            continue
        bname = (R.flatten_text(block.get("name")) or "").strip()
        btype = str(block.get("type") or "").strip()
        bval = (R.flatten_text(block.get("value")) or "").strip()

        if bname == "Описание" and bval and not description:
            description = bval[:1500]
        elif bname == "Состав" and bval and not composition:
            composition = bval[:1000]
        elif btype == "nutritionFactsType":
            for p in _as_list(block.get("parameters")):
                if not isinstance(p, dict):
                    continue
                pn = R.flatten_text(p.get("name")) or ""
                pv = R.flatten_text(p.get("value")) or ""
                if pn and pv:
                    nutrition[pn] = pv
        elif btype == "tableType":
            for p in _as_list(block.get("parameters")):
                if not isinstance(p, dict):
                    continue
                pn = R.flatten_text(p.get("name")) or ""
                pv = R.flatten_text(p.get("value")) or ""
                if not pn or not pv:
                    continue
                if len(characteristics) < 25:
                    characteristics[pn] = pv
                low_pn = pn.lower()
                if low_pn == "бренд" and not brand:
                    brand = pv
                elif low_pn == "производитель" and not manufacturer:
                    manufacturer = pv
                elif low_pn == "вес, кг" and weight_from_table_g is None:
                    try:
                        kg = float(pv.replace(",", "."))
                        if math.isfinite(kg) and 0 < kg <= 100:
                            weight_from_table_g = round(kg * 1000.0)
                    except ValueError:
                        pass

    return {
        "description": description,
        "composition": composition,
        "brand": brand,
        "manufacturer": manufacturer,
        "weight_from_table_g": weight_from_table_g,
        "nutrition_per_100g": nutrition,
        "characteristics": characteristics,
    }


def parse_card(payload: Any, *, product_id: str, store_code: str) -> tuple[dict[str, Any], list[str]]:
    """Parse ``GET /webgate/v2/goods/{id}/stores/{storeCode}`` JSON into normalized card dict and warnings."""
    if not isinstance(payload, dict):
        raise ValueError("magnit card payload is not a JSON object")
    pid = extract_product_id(str(payload.get("id") or product_id)) or product_id
    title = R.flatten_text(payload.get("name")) or ""
    if not title:
        raise ValueError("magnit card payload lacks product name")

    seo_code = str(payload.get("seoCode") or "").strip()
    badges, is_loyalty = _extract_badges(payload.get("badges"))
    in_stock, quantity = _parse_stock(payload)
    pricing = _parse_pricing_and_weight(
        payload,
        title=title,
        in_stock=in_stock,
        is_loyalty_card=is_loyalty,
    )
    details = _parse_details_blocks(payload.get("details"))
    if pricing["weight_g"] is None and details["weight_from_table_g"] is not None:
        pricing["weight_g"] = details["weight_from_table_g"]

    rating, rating_count, review_count = _parse_rating(payload.get("ratings"))
    pickup_only = payload.get("pickupOnly") if isinstance(payload.get("pickupOnly"), bool) else None
    item_store = str(payload.get("storeCode") or store_code).strip()

    warnings: list[str] = []
    if in_stock is False:
        warnings.append("info:out_of_stock: item is currently unavailable at this Magnit store (prices set to None)")
    elif pricing["price_kind"] == "loyalty_card":
        warnings.append(
            "info:loyalty_card_only: Magnit quotes only a conditional 'По карте' (Карта Магнит Плюс) "
            "price for this item (price_rub=None; see card_price_rub)"
        )
    elif pricing["price_rub"] is None and pricing["card_price_rub"] is None:
        warnings.append("no_price: Magnit card returned no usable positive price")

    card = {
        "product_id": pid,
        "seo_code": seo_code,
        "title": title,
        "brand": details["brand"],
        "manufacturer": details["manufacturer"],
        "description": details["description"],
        "composition": details["composition"],
        **pricing,
        "in_stock": in_stock,
        "quantity": quantity,
        "pickup_only": pickup_only,
        "rating": rating,
        "rating_count": rating_count,
        "review_count": review_count,
        "badges": badges,
        "nutrition_per_100g": details["nutrition_per_100g"],
        "characteristics": details["characteristics"],
        "store_code": item_store,
        "url": canonical_product_url(pid, seo_code),
        "image": _first_image(payload.get("gallery")),
    }
    return card, warnings


# END_BLOCK_PUBLIC_PARSERS
