"""Pure JSON parser and normalizer for Lenta (lenta.com) api-gateway v1 responses.

No network, no asyncio, no FastMCP — pure offline functions tested directly
against trimmed real captures from ``lenta.com/api-gateway/v1/catalog/items``.

Grocery data-truth invariants enforced here (verified live 2026-12-04):
  1. **Карта №1 (Карта Лента) separation:** Lenta returns BOTH ``priceRegular``
     (without card) and ``price`` (with card when ``isLoyaltyCardPrice=true``)
     in integer kopecks. Regular everyday ``price_rub`` ALWAYS receives
     ``priceRegular`` when ``isLoyaltyCardPrice=true`` (or ``isSubscriptionPrice=true``),
     while the conditional loyalty-card price stays strictly in ``card_price_rub``.
  2. **Bulk / wholesale tiers:** ``quantityDiscount`` / ``quantityDiscountPromo``
     entries populate ``wholesale_price_rub`` + ``wholesale_min_qty`` and NEVER
     overwrite single-unit ``price_rub``.
  3. **Zero / missing / out-of-stock / blocked-for-sale prices:** always ``None``,
     never ``0`` (including ``features.isBlockedForSale=true`` or ``count == 0``).
  4. **Weighted produce:** ``features.isWeight=true`` preserves selling quantum
     in ``unit`` (e.g. ``"0.7 кг"``) and ``weight_g`` (``700``), regular/card
     quantum prices in ``price_rub``/``card_price_rub``, and regular/card per-kg
     rates from ``costRegular``/``cost`` in ``unit_price_rub``/``card_unit_price_rub``
     with ``unit_price_label="1 кг"``.
  5. **Zero PII (R-NO-PERSONAL-DATA):** embedded card ``reviews`` only contribute
     their count; reviewer ``userName`` and ``userPic`` are never emitted.
"""
# START_MODULE_CONTRACT
# PURPOSE: Parse Lenta api-gateway v1 search and card JSON into normalized dicts with grocery price/weight truth.
# SCOPE: Host/ID validation, challenge detection, kopeck-to-RUB coercion, regular/card/wholesale/weight parsing, zero PII.
# DEPENDS: stdlib math,re,typing; mcp_core.grocery_labels, mcp_core.kit, mcp_core.resilience.
# LINKS: M-LENTA; M-LENTA-PARSER; M-RESILIENCE; M-KIT; R-LENTA-CONNECTOR.prices; R-NO-FABRICATION; R-INPUT-TRUST; R-OUTPUT-PAGE-URLS; R-NO-PERSONAL-DATA.
#        M-GROCERY-LABELS; R-GROCERY-ADVISOR.evidence; R-GROCERY-ADVISOR.exclusions.
# KEYWORDS: bulk discount, fractional threshold, sale quantum, repeated attributes, trace warning.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# extract_product_id: Validate a numeric Lenta item ID or host-checked lenta.com /product/<slug>-<id>/ URL.
# canonical_product_url: Build and host-check https://lenta.com/product/<slug>-<id>/.
# normalize_image_url: Accept only allowlisted HTTPS Lenta CDN image URLs.
# looks_like_challenge: Detect Qrator or WAF HTML challenge shells on non-JSON replies.
# parse_search: Parse POST /api-gateway/v1/catalog/items JSON into normalized items and totals.
# _parse_attributes: Resolve ordered declarations before deriving both public attributes and direct label fields.
# parse_card: Parse GET /api-gateway/v1/catalog/items/{id} JSON into card detail and warnings (zero PII).
# _parse_wholesale: Keep the lowest tier with an exact whole-unit minimum, separate from the weight quantum.
# END_MODULE_MAP

from __future__ import annotations

import math
import re
from typing import Any

from mcp_core import resilience as R
from mcp_core.grocery_labels import COMPOSITION_LIMIT, LabelMap
from mcp_core.kit import host_checked_id, page_link, url_on_hosts

SITE_BASE = "https://lenta.com"
ALLOWED_HOSTS: tuple[str, ...] = ("lenta.com", "www.lenta.com")
IMAGE_HOSTS: tuple[str, ...] = ("cdn.api.lenta.com", "lenta.com", "www.lenta.com", ".lenta.com")

_BARE_ID_RE = re.compile(r"^\d{3,10}$")
_PATH_ID_RE = re.compile(r"^/product/(?:[A-Za-z0-9_\-]+-)?(\d{3,10})/?$")
_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]{0,180}$")

_MASS_RE = re.compile(r"(?<!\d)(\d+(?:[.,]\d+)?)\s*(кг|г|гр)(?![А-Яа-яA-Za-z])", re.IGNORECASE)
_VOL_RE = re.compile(r"(?<!\d)(\d+(?:[.,]\d+)?)\s*(мл|л)(?![А-Яа-яA-Za-z])", re.IGNORECASE)
_DISCOUNT_PCT_RE = re.compile(r"-\s*(\d{1,2})\s*%")

_CHALLENGE_MARKERS: tuple[str, ...] = (
    "/__qrator/",
    "qauth.js",
    "qrator",
    "servicepipe",
    "ddos-guard",
    "cf-browser-verification",
    "smartcaptcha",
)


# START_BLOCK_VALIDATION_AND_URLS


def extract_product_id(raw: str) -> str | None:
    """Validate a positive numeric Lenta item ID from bare digits or a lenta.com product URL."""
    pid = host_checked_id(raw, hosts=ALLOWED_HOSTS, path_re=_PATH_ID_RE, bare_re=_BARE_ID_RE)
    if not pid or set(pid) == {"0"}:
        return None
    return pid


def canonical_product_url(product_id: str, slug: Any = "") -> str:
    """Build a host-checked canonical lenta.com product page URL."""
    clean_slug = str(slug).strip() if isinstance(slug, str) else ""
    if clean_slug and _SLUG_RE.fullmatch(clean_slug):
        path = f"/product/{clean_slug}-{product_id}/"
    else:
        path = f"/product/{product_id}/"
    return page_link(path, SITE_BASE, ALLOWED_HOSTS)


def normalize_image_url(raw: Any) -> str:
    """Keep only allowlisted HTTPS Lenta CDN image URLs."""
    if not isinstance(raw, str):
        return ""
    value = raw.strip()
    if not value or "\\" in value or ".." in value:
        return ""
    if value.startswith("https://") and url_on_hosts(value, IMAGE_HOSTS):
        return value
    return ""


def looks_like_challenge(text: str) -> bool:
    """True when a response is a Qrator or WAF HTML wall instead of JSON."""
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


def _scalar_id_str(raw: Any) -> str:
    """Return stripped text for scalar str/int identifiers; never stringify dicts, lists, or bools."""
    if raw is None or isinstance(raw, bool):
        return ""
    if isinstance(raw, int):
        return str(raw)
    if isinstance(raw, str):
        return raw.strip()
    return ""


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


def _parse_measure_text(text: str) -> tuple[int | None, int | None]:
    """Parse unambiguous single package ``(weight_g, volume_ml)`` from package/display string."""
    mass_matches = _MASS_RE.findall(text)
    vol_matches = _VOL_RE.findall(text)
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


def _format_qty(value: float) -> str:
    if value == int(value):
        return str(int(value))
    return f"{value:g}"


def _parse_stock(raw_item: dict[str, Any]) -> tuple[bool | None, int | None]:
    """Derive ``(in_stock, quantity)`` honoring ``features.isBlockedForSale`` and ``count``."""
    features = _as_dict(raw_item.get("features"))
    blocked = features.get("isBlockedForSale")
    count = R.coerce_int(raw_item.get("count"))
    if count is not None and count < 0:
        count = None
    if blocked is True:
        return False, count
    if count is not None:
        return count > 0, count
    if blocked is False:
        return True, None
    return None, None


def _parse_wholesale(raw_item: dict[str, Any], *, in_stock: bool | None) -> tuple[float | None, int | None]:
    """Extract lowest bulk-tier price and minimum quantity from quantityDiscount / quantityDiscountPromo."""
    if in_stock is False:
        return None, None
    best_price: float | None = None
    best_qty: int | None = None
    for key in ("quantityDiscount", "quantityDiscountPromo"):
        for tier in _as_list(raw_item.get(key)):
            if not isinstance(tier, dict):
                continue
            raw_qty = R.first_present(tier, "quantity", "minQuantity", "fromQuantity")
            price = _parse_kopecks(R.first_present(tier, "price", "cost", "pricePerUnit"))
            # coerce_int truncates floats. Never qualify fewer units by rounding a tier down.
            if isinstance(raw_qty, float) and not raw_qty.is_integer():
                continue
            qty = R.coerce_int(raw_qty)
            if qty is None or qty < 2 or price is None:
                continue
            if best_price is None or price < best_price:
                best_price = price
                best_qty = qty
    return best_price, best_qty


def _parse_discount_badge(raw_badges: Any) -> int | None:
    badges = _as_dict(raw_badges)
    for entry in _as_list(badges.get("discount")):
        if not isinstance(entry, dict):
            continue
        title = R.flatten_text(entry.get("title")) or ""
        m = _DISCOUNT_PCT_RE.search(title)
        if m:
            pct = int(m.group(1))
            if 1 <= pct <= 99:
                return pct
    return None


def _parse_pricing_and_units(raw_item: dict[str, Any], *, in_stock: bool | None) -> dict[str, Any]:
    """Separate regular everyday price from Карта №1, wholesale tiers, and weighted unit rates."""
    prices = _as_dict(raw_item.get("prices"))
    features = _as_dict(raw_item.get("features"))
    units = _as_dict(raw_item.get("units"))
    weight = _as_dict(raw_item.get("weight"))
    display = _as_dict(raw_item.get("display"))

    is_weighted = bool(features.get("isWeight") is True)
    is_loyalty = bool(prices.get("isLoyaltyCardPrice") is True)
    is_subscription = bool(prices.get("isSubscriptionPrice") is True)
    is_conditional = is_loyalty or is_subscription

    if in_stock is False:
        price_rub: float | None = None
        card_price_rub: float | None = None
        old_price_rub: float | None = None
        discount_percent: int | None = None
        unit_price_rub: float | None = None
        card_unit_price_rub: float | None = None
    else:
        p_regular = _parse_kopecks(prices.get("priceRegular"))
        p_current = _parse_kopecks(prices.get("price"))
        c_regular = _parse_kopecks(prices.get("costRegular"))
        c_current = _parse_kopecks(prices.get("cost"))

        if is_conditional:
            # Everyday regular price NEVER uses the Карта №1 / subscription price.
            price_rub = p_regular
            card_price_rub = p_current
            old_price_rub = None
            if is_weighted:
                unit_price_rub = c_regular
                card_unit_price_rub = c_current
            else:
                unit_price_rub = None
                card_unit_price_rub = None
        else:
            price_rub = p_current if p_current is not None else p_regular
            card_price_rub = None
            old_price_rub = (
                p_regular if (p_regular is not None and price_rub is not None and p_regular > price_rub) else None
            )
            if is_weighted:
                unit_price_rub = c_current if c_current is not None else c_regular
                card_unit_price_rub = None
            else:
                unit_price_rub = None
                card_unit_price_rub = None
        discount_percent = _parse_discount_badge(raw_item.get("badges"))

    wholesale_price_rub, wholesale_min_qty = _parse_wholesale(raw_item, in_stock=in_stock)
    # The public conditional field historically coalesces card and subscription amounts.
    # Only affirmative, unambiguous native flags can prove a card alone unlocks this rate.
    scope = "unknown"
    if prices.get("isSubscriptionPrice") is False and features.get("isPersonalPrice") is False:
        if is_loyalty and prices.get("isQuantPrice") is False and card_price_rub is not None:
            scope = "card"
        elif prices.get("isLoyaltyCardPrice") is False and wholesale_price_rub is not None:
            scope = "quantity"

    sale_unit = (R.flatten_text(units.get("saleUnit")) or "шт").strip()
    sale_qty_raw = units.get("saleUnitQuantity")
    sale_qty: float | None = None
    if (
        isinstance(sale_qty_raw, (int, float))
        and not isinstance(sale_qty_raw, bool)
        and math.isfinite(sale_qty_raw)
        and sale_qty_raw > 0
    ):
        sale_qty = float(sale_qty_raw)

    weight_g: int | None = None
    volume_ml: int | None = None
    unit_price_label = ""

    if is_weighted:
        if sale_qty is not None:
            unit = f"{_format_qty(sale_qty)} {sale_unit}".strip()
            if sale_unit.lower() == "кг":
                weight_g = round(sale_qty * 1000.0)
            elif sale_unit.lower() in ("г", "гр"):
                weight_g = round(sale_qty)
        else:
            unit = sale_unit
        if weight_g is None:
            net = R.coerce_int(weight.get("net"))
            if net is not None and net > 0:
                weight_g = net
        unit_price_label = f"1 {sale_unit}".strip()
    else:
        unit = sale_unit or "шт"
        pkg_text = (R.flatten_text(display.get("package")) or R.flatten_text(weight.get("package")) or "").strip()
        if pkg_text:
            weight_g, volume_ml = _parse_measure_text(pkg_text)
        if weight_g is None and volume_ml is None:
            net = R.coerce_int(weight.get("net"))
            if net is not None and net > 0:
                weight_g = net

    return {
        "price_rub": price_rub,
        "card_price_rub": card_price_rub,
        "promotion_scope": scope,
        "wholesale_price_rub": wholesale_price_rub,
        "wholesale_min_qty": wholesale_min_qty,
        "old_price_rub": old_price_rub,
        "discount_percent": discount_percent,
        "is_weighted": is_weighted,
        "unit": unit,
        "weight_g": weight_g,
        "volume_ml": volume_ml,
        "unit_price_rub": unit_price_rub,
        "card_unit_price_rub": card_unit_price_rub,
        "unit_price_label": unit_price_label,
    }


def _parse_rating(raw: Any) -> tuple[float | None, int | None]:
    node = _as_dict(raw)
    rate = R.coerce_rating(node.get("rate"))
    if rate is not None and rate <= 0:
        rate = None
    votes = R.coerce_int(node.get("votes"))
    if votes is not None and votes < 0:
        votes = None
    return rate, votes


def _first_image(raw_images: Any) -> str:
    for entry in _as_list(raw_images):
        if not isinstance(entry, dict):
            continue
        for key in ("medium", "large", "preview", "original", "icon"):
            url = normalize_image_url(entry.get(key))
            if url:
                return url
    return ""


# END_BLOCK_NORMALIZATION_HELPERS
# START_BLOCK_PUBLIC_PARSERS


def parse_search(payload: Any) -> dict[str, Any]:
    """Parse ``POST /api-gateway/v1/catalog/items`` JSON into normalized item dicts and total."""
    if not isinstance(payload, dict):
        raise ValueError("lenta search payload is not a JSON object")
    raw_items = payload.get("items")
    if not isinstance(raw_items, list):
        raise ValueError("lenta search payload lacks an 'items' list")

    items: list[dict[str, Any]] = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        pid = extract_product_id(_scalar_id_str(raw.get("id"))) or ""
        raw_slug = raw.get("slug")
        slug = raw_slug.strip() if isinstance(raw_slug, str) else ""
        title = R.flatten_text(raw.get("name")) or R.flatten_text(_as_dict(raw.get("display")).get("name")) or ""
        in_stock, quantity = _parse_stock(raw)
        pricing = _parse_pricing_and_units(raw, in_stock=in_stock)
        rating, rating_count = _parse_rating(raw.get("rating"))
        store_id = R.coerce_int(raw.get("storeId"))
        items.append(
            {
                "product_id": pid,
                "slug": slug,
                "title": title,
                **pricing,
                "in_stock": in_stock,
                "quantity": quantity,
                "rating": rating,
                "rating_count": rating_count,
                "store_id": store_id,
                "url": canonical_product_url(pid, slug) if pid else "",
                "image": _first_image(raw.get("images")),
            }
        )

    total = R.coerce_int(payload.get("total"))
    return {
        "items": items,
        "total": total,
        "warnings": [],
    }


def _parse_attributes(raw_attrs: Any) -> dict[str, Any]:
    """Extract brand, manufacturer, country, description, composition, storage, and attribute map."""
    brand = ""
    manufacturer_key = country_key = composition_key = storage_key = ""
    description = ""
    labels = LabelMap(25)

    for entry in _as_list(raw_attrs):
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            labels.incomplete = True
            continue
        name = entry["name"].strip()
        raw_alias = entry.get("alias")
        alias = raw_alias.strip().lower() if isinstance(raw_alias, str) else ""
        low = name.lower()
        if low not in ("описание", "полное название товара"):
            labels.add(name, entry.get("value"))
        if not name:
            continue
        if alias == "brand" or low == "бренд":
            brand = brand or R.flatten_text(entry.get("value")) or ""
        elif alias == "description" or low == "описание":
            description = description or (R.flatten_text(entry.get("value")) or "")[:1500]
        elif alias == "ingredients" or low == "состав":
            composition_key = composition_key or name
        elif low == "производитель":
            manufacturer_key = manufacturer_key or name
        elif low == "страна":
            country_key = country_key or name
        elif low == "условия хранения":
            storage_key = storage_key or name

    # Direct fields must not resurrect the first value of a disputed map entry.
    attrs = labels.project()
    return {
        "brand": brand,
        "manufacturer": attrs.get(manufacturer_key, ""),
        "country": attrs.get(country_key, ""),
        "description": description,
        "composition": attrs.get(composition_key, "")[:COMPOSITION_LIMIT],
        "storage_conditions": attrs.get(storage_key, "")[:500],
        "attributes": attrs,
        "incomplete_labels": labels.incomplete,
    }


def _parse_nutrition(raw: Any) -> dict[str, float]:
    node = _as_dict(raw)
    out: dict[str, float] = {}
    for key in ("calories", "protein", "fat", "carbs"):
        val = node.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val) and val >= 0:
            out[key] = float(val)
    return out


def parse_card(payload: Any, *, product_id: str) -> tuple[dict[str, Any], list[str]]:
    """Parse ``GET /api-gateway/v1/catalog/items/{id}`` JSON into normalized card dict and warnings.

    Embedded reviews are counted only; reviewer names/avatars are never included (R-NO-PERSONAL-DATA).
    """
    if not isinstance(payload, dict):
        raise ValueError("lenta card payload is not a JSON object")
    raw_id = payload.get("id")
    upstream_pid = extract_product_id(_scalar_id_str(raw_id))
    if upstream_pid != product_id:
        raise ValueError(f"lenta card upstream id {raw_id!r} does not match requested product_id {product_id!r}")
    pid = upstream_pid
    title = R.flatten_text(payload.get("name")) or R.flatten_text(_as_dict(payload.get("display")).get("name")) or ""
    if not title:
        raise ValueError("lenta card payload lacks product name")

    raw_slug = payload.get("slug")
    slug = raw_slug.strip() if isinstance(raw_slug, str) else ""
    in_stock, quantity = _parse_stock(payload)
    pricing = _parse_pricing_and_units(payload, in_stock=in_stock)
    rating, rating_count = _parse_rating(payload.get("rating"))
    store_id = R.coerce_int(payload.get("storeId"))
    attr_info = _parse_attributes(payload.get("attributes"))
    nutrition = _parse_nutrition(payload.get("nutrition"))
    reviews_list = payload.get("reviews")
    review_count = len(reviews_list) if isinstance(reviews_list, list) else None

    warnings: list[str] = []
    if attr_info["incomplete_labels"]:
        warnings.append("info:incomplete_labels: Lenta attributes are incomplete or conflicting")
    if in_stock is False:
        warnings.append("info:out_of_stock: item is out of stock or blocked for sale at this Lenta store (prices=None)")
    elif pricing["price_rub"] is None and pricing["card_price_rub"] is not None:
        warnings.append(
            "info:loyalty_card_only: Lenta quotes only a conditional 'Карта №1' price for this item "
            "(price_rub=None; see card_price_rub)"
        )
    elif pricing["price_rub"] is None and pricing["card_price_rub"] is None:
        warnings.append("no_price: Lenta card returned no usable positive price")

    card = {
        "product_id": pid,
        "slug": slug,
        "title": title,
        "brand": attr_info["brand"],
        "manufacturer": attr_info["manufacturer"],
        "country": attr_info["country"],
        "description": attr_info["description"],
        "composition": attr_info["composition"],
        "storage_conditions": attr_info["storage_conditions"],
        **pricing,
        "in_stock": in_stock,
        "quantity": quantity,
        "rating": rating,
        "rating_count": rating_count,
        "review_count": review_count,
        "nutrition_per_100g": nutrition,
        "attributes": attr_info["attributes"],
        "store_id": store_id,
        "url": canonical_product_url(pid, slug),
        "image": _first_image(payload.get("images")),
    }
    return card, warnings


# END_BLOCK_PUBLIC_PARSERS
