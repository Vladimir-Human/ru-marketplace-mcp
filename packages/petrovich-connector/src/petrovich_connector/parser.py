"""Pure parsing and validation logic for Petrovich (petrovich.ru) catalog payloads.

Zero network calls, zero I/O, zero async code — every function here takes raw
strings or decoded JSON structures and returns normalized dicts/primitives so
offline tests exercise the exact production parser against real captures.

Key upstream truths verified live on moscow.petrovich.ru (2026-12-04):
- Search uses ``GET https://api.petrovich.ru/catalog/v5/search-d`` returning
  ``{state: {code, title}, data: {products: [...] | null, pagination: {total}}}``.
  Zero matches returns ``products: null`` (not an empty list).
- Product cards use ``GET https://api.petrovich.ru/catalog/v5/products/{code}``
  returning ``{state: {code, title}, data: {product: {...}}}``.
  Nonexistent codes answer HTTP 404 with ``{state: {code: 20200, title: "Ничего не найдено"}}``.
- **Regular retail vs «Карта Петрович» club pricing:** ``price.retail`` is the
  everyday single-unit price for every buyer; ``price.gold`` is the conditional
  club-card price. ``price_rub`` ALWAYS reads ``price.retail`` and NEVER
  substitutes ``price.gold``; ``card_price_rub`` is populated only when
  ``price.gold < price.retail``.
- **Dual-unit products (tiles, drywall):** ``unit_title`` + ``price.retail``
  carry the sellable pack/unit price; ``unit_title_alt`` + ``price_alt.retail``
  carry the alternate reference unit (e.g. per ``м2``) when ``has_alt_unit`` is
  true. Both stay in separate fields so pack and per-m2 prices never mix.
- **Availability:** ``is_can_buy=True`` and ``is_active=True`` mark actively
  purchasable items (even when ``is_not_in_stock=True`` signals 4-day supply /
  sales-floor stock); ``is_can_buy=False`` or ``is_active=False`` marks
  unavailable items and blanks all prices to ``None`` (R-NO-FABRICATION).
"""
# START_MODULE_CONTRACT
# PURPOSE: Parse and validate Petrovich product IDs, URLs, v5 search/card JSON payloads, and Qrator walls offline.
# SCOPE: Pure deterministic parsing only; no httpx, asyncio, FastMCP, Playwright, or filesystem I/O.
# DEPENDS: mcp_core.kit (host_checked_id, page_link, url_on_hosts); mcp_core.resilience; stdlib html, re, collections.abc, typing.
# LINKS: M-PETROVICH; M-KIT; M-RESILIENCE; R-PETROVICH-CONNECTOR; R-NO-FABRICATION; R-INPUT-TRUST; R-NAV-HOSTS.invariant; R-OUTPUT-PAGE-URLS.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# SITE_BASE/API_BASE/PAGE_HOSTS/FETCH_HOSTS/IMAGE_HOSTS: Strict host allowlist constants for petrovich.ru.
# SEARCH_REQUIRED_FAMILIES: Key families checked by resilience.shape_drift_warning.
# extract_product_id: Validate bare numeric codes or petrovich.ru /product/<code> URLs strictly by host and shape.
# product_url: Build canonical https://moscow.petrovich.ru/product/<code>/ checked against PAGE_HOSTS.
# image_url: Normalize protocol-relative //cs.p-static.ru/... image URLs safely.
# parse_stock: Normalize is_can_buy/is_active/is_not_in_stock/supply_days.
# resolve_prices: Compute retail price_rub, separate card_price_rub, old_price_rub, discount_percent, and alt-unit prices.
# parse_product_row: Normalize one v5 product object from search or card responses.
# parse_search_payload: Parse catalog/v5/search-d JSON envelope (including products: null empty results).
# parse_card_payload: Parse catalog/v5/products/<code> JSON envelope with identity verification and specs.
# looks_like_challenge: Detect Qrator / WAF HTML walls in non-JSON bodies.
# END_MODULE_MAP

from __future__ import annotations

import html as html_lib
import re
from collections.abc import Mapping
from typing import Any

from mcp_core import resilience as R
from mcp_core.kit import host_checked_id, page_link, url_on_hosts

# START_BLOCK_CONSTANTS
SITE_BASE = "https://moscow.petrovich.ru"
API_BASE = "https://api.petrovich.ru"
PAGE_HOSTS: tuple[str, ...] = ("moscow.petrovich.ru", "spb.petrovich.ru", "petrovich.ru")
FETCH_HOSTS: tuple[str, ...] = ("moscow.petrovich.ru", "spb.petrovich.ru", "petrovich.ru", "api.petrovich.ru")
IMAGE_HOSTS: tuple[str, ...] = ("cs.p-static.ru", ".p-static.ru")

SEARCH_REQUIRED_FAMILIES: tuple[tuple[str, ...], ...] = (
    ("data.products[].code",),
    ("data.products[].title",),
    ("data.products[].price.retail",),
)

_BARE_ID_RE = re.compile(r"^[1-9]\d{0,11}$")
_PRODUCT_PATH_RE = re.compile(r"^/product/([1-9]\d{0,11})/?$")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_NBSP_RE = re.compile(r"&nbsp;?", re.IGNORECASE)
_WS_RE = re.compile(r"\s+")

_CHALLENGE_MARKERS: tuple[str, ...] = (
    "/__qrator/",
    "qrator",
    "qauth.js",
    "ddos-guard",
    "servicepipe",
    "/xpvnsulc/",
    "checking your browser",
    "cf-challenge",
    "smartcaptcha",
    "captcha-container",
)

_MAX_SPECS = 80
_MAX_DESCRIPTION_CHARS = 2_000
# END_BLOCK_CONSTANTS


# START_BLOCK_INPUT_AND_LINKS
def extract_product_id(product_id_or_url: str) -> str | None:
    """Extract a validated numeric Petrovich product code from a bare code or petrovich.ru URL.

    Rejects foreign hosts, fetch-only ``api.petrovich.ru``, malformed authorities,
    path traversal, leading-zero codes, and non-product paths.
    """
    if not isinstance(product_id_or_url, str):
        return None
    return host_checked_id(
        product_id_or_url,
        hosts=PAGE_HOSTS,
        path_re=_PRODUCT_PATH_RE,
        bare_re=_BARE_ID_RE,
    )


def product_url(product_id: str) -> str:
    """Build a canonical product URL confined to ``PAGE_HOSTS`` (R-OUTPUT-PAGE-URLS)."""
    pid = (product_id or "").strip()
    if not _BARE_ID_RE.fullmatch(pid):
        return ""
    return page_link(f"/product/{pid}/", SITE_BASE, PAGE_HOSTS)


def image_url(raw_cover: object, raw_images: object = None) -> str:
    """Normalize a Petrovich product image URL strictly confined to ``IMAGE_HOSTS``."""
    candidates: list[object] = [raw_cover]
    if isinstance(raw_images, list):
        candidates.extend(raw_images[:3])
    for item in candidates:
        if not isinstance(item, str):
            continue
        cleaned = item.strip()
        if not cleaned or "\\" in cleaned:
            continue
        if cleaned.startswith("//"):
            cleaned = "https:" + cleaned
        if cleaned.startswith("https://") and url_on_hosts(cleaned, IMAGE_HOSTS):
            return cleaned
    return ""


def clean_markup(value: object) -> str:
    """Strip inline HTML tags and entities into normalized plain text."""
    if not isinstance(value, str) or not value.strip():
        return ""
    text = _NBSP_RE.sub(" ", value)
    text = _HTML_TAG_RE.sub(" ", text)
    text = html_lib.unescape(text)
    return _WS_RE.sub(" ", text).strip()


def _clean_text(value: object) -> str:
    text = R.flatten_text(value)
    return clean_markup(text) if text else ""


# END_BLOCK_INPUT_AND_LINKS


# START_BLOCK_PRICE_STOCK_RATING
def parse_stock(raw: Mapping[str, Any]) -> tuple[bool | None, bool, int | None]:
    """Derive ``(in_stock, supply_on_order, supply_days)`` from Petrovich stock flags."""
    can_buy = raw.get("is_can_buy")
    active = raw.get("is_active")
    not_in_stock = raw.get("is_not_in_stock")

    in_stock: bool | None
    if can_buy is False or active is False:
        in_stock = False
    elif can_buy is True and active is not False:
        in_stock = True
    else:
        in_stock = None

    supply_on_order = bool(in_stock is True and not_in_stock is True)
    days = R.coerce_int(raw.get("supply_days"))
    supply_days = days if (days is not None and days > 0) else None
    return in_stock, supply_on_order, supply_days


def _is_nonempty_unparsed(raw_value: object, parsed: float | None) -> bool:
    if parsed is not None or raw_value is None or isinstance(raw_value, bool):
        return False
    if isinstance(raw_value, (int, float)):
        return raw_value != 0
    if isinstance(raw_value, str):
        stripped = raw_value.strip()
        return bool(stripped) and stripped not in {"0", "0.0", "0,0", "0.00"}
    return True


# START_CONTRACT: resolve_prices
# PURPOSE: Separate regular retail price (price.retail), conditional 'Карта Петрович' club price (price.gold), promo old price, and dual-unit prices.
# INPUTS: Raw upstream product mapping and parsed in_stock verdict.
# OUTPUTS: Dict with price_rub, card_price_rub, old_price_rub, discount_percent, alt_unit_price_rub, alt_unit_card_price_rub, warnings.
# SIDE_EFFECTS: None (pure function).
# END_CONTRACT: resolve_prices
def resolve_prices(raw: Mapping[str, Any], *, in_stock: bool | None) -> dict[str, Any]:
    """Resolve retail, club-card, struck promo, and alternate-unit prices without fabrication.

    Unavailable items (``in_stock is False``) ALWAYS blank all price fields to ``None``.
    ``price_rub`` ALWAYS reflects ``price.retail`` and NEVER substitutes ``price.gold``.
    """
    empty: dict[str, Any] = {
        "price_rub": None,
        "card_price_rub": None,
        "old_price_rub": None,
        "discount_percent": None,
        "alt_unit_price_rub": None,
        "alt_unit_card_price_rub": None,
        "warnings": [],
    }
    if in_stock is False:
        return empty

    price_obj = raw.get("price")
    if not isinstance(price_obj, Mapping):
        return empty

    raw_retail = price_obj.get("retail")
    raw_gold = price_obj.get("gold")
    raw_prev = price_obj.get("previous_price_retail")

    retail = R.coerce_price(raw_retail)
    gold = R.coerce_price(raw_gold)
    prev = R.coerce_price(raw_prev)

    warnings: list[str] = []
    if _is_nonempty_unparsed(raw_retail, retail):
        warnings.append(f"price_unparseable: raw price.retail {raw_retail!r} refused")
    if _is_nonempty_unparsed(raw_prev, prev):
        warnings.append(f"price_unparseable: raw previous_price_retail {raw_prev!r} refused")

    card_price = gold if (retail is not None and gold is not None and gold < retail) else None
    old_price = prev if (retail is not None and prev is not None and prev > retail) else None
    discount_percent: int | None = None
    if retail is not None and old_price is not None and old_price > retail:
        pct = round((1.0 - retail / old_price) * 100)
        discount_percent = pct if pct > 0 else None

    alt_retail: float | None = None
    alt_card: float | None = None
    if raw.get("has_alt_unit") is True and isinstance(raw.get("price_alt"), Mapping):
        alt_obj = raw["price_alt"]
        alt_retail = R.coerce_price(alt_obj.get("retail"))
        alt_gold = R.coerce_price(alt_obj.get("gold"))
        if alt_retail is not None and alt_gold is not None and alt_gold < alt_retail:
            alt_card = alt_gold

    return {
        "price_rub": retail,
        "card_price_rub": card_price,
        "old_price_rub": old_price,
        "discount_percent": discount_percent,
        "alt_unit_price_rub": alt_retail,
        "alt_unit_card_price_rub": alt_card,
        "warnings": warnings,
    }


def parse_rating(raw_rating: object, raw_reviews: object) -> tuple[float | None, int | None]:
    """Normalize 1..5 rating and review count; unrated items (0 reviews) return ``rating=None``."""
    reviews = R.coerce_int(raw_reviews)
    if reviews is not None and reviews < 0:
        reviews = None
    if reviews == 0:
        return None, 0
    rating = R.coerce_rating(raw_rating)
    if rating is None or rating <= 0:
        rating = None
    return rating, reviews


# END_BLOCK_PRICE_STOCK_RATING


# START_BLOCK_SPECS_AND_METADATA
def _extract_properties(raw: Mapping[str, Any]) -> tuple[list[dict[str, str]], str, str]:
    """Extract normalized specs plus structured ``brand`` and ``mpn`` strictly from ``properties[]``."""
    props = raw.get("properties")
    if not isinstance(props, list):
        return [], "", ""
    specs: list[dict[str, str]] = []
    brand = ""
    artikul = ""
    model_val = ""
    for entry in props:
        if not isinstance(entry, Mapping):
            continue
        slug = str(entry.get("slug") or "").strip().lower()
        label = _clean_text(entry.get("title"))
        unit = _clean_text(entry.get("unit"))
        raw_vals = entry.get("value")
        vals: list[str] = []
        if isinstance(raw_vals, list):
            for v in raw_vals:
                text = _clean_text(v.get("title") if isinstance(v, Mapping) else v)
                if text:
                    vals.append(text)
        else:
            text = _clean_text(raw_vals)
            if text:
                vals.append(text)
        joined = ", ".join(vals)
        if not joined:
            continue
        value_with_unit = f"{joined} {unit}".strip() if (unit and not joined.endswith(unit)) else joined
        if len(specs) < _MAX_SPECS and label:
            specs.append({"label": label, "value": value_with_unit})
        if slug == "brend" or label.lower() == "бренд":
            brand = brand or joined
        elif slug == "artikul" or label.lower() == "артикул":
            artikul = artikul or joined
        elif slug == "model" or label.lower() == "модель":
            model_val = model_val or joined
    return specs, brand, artikul or model_val


def _extract_category_path(raw: Mapping[str, Any]) -> list[str]:
    crumbs = raw.get("breadcrumbs")
    if not isinstance(crumbs, list):
        return []
    out: list[str] = []
    for node in crumbs:
        if isinstance(node, Mapping):
            title = _clean_text(node.get("title"))
            if title:
                out.append(title)
    return out


def _extract_description(raw: Mapping[str, Any]) -> str:
    text = clean_markup(raw.get("description_no_html")) or clean_markup(raw.get("description"))
    if not text:
        text = clean_markup(raw.get("summary_description"))
    if len(text) > _MAX_DESCRIPTION_CHARS:
        return text[: _MAX_DESCRIPTION_CHARS - 3].rstrip() + "..."
    return text


def _parse_positive_float(raw: object) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    val = R.coerce_price(raw)
    return val if (val is not None and val > 0) else None


# END_BLOCK_SPECS_AND_METADATA


# START_BLOCK_PAYLOAD_PARSERS
def parse_product_row(raw: Any) -> tuple[dict[str, Any], list[dict[str, str]], list[str]]:
    """Normalize one Petrovich v5 product object from search or product detail JSON."""
    if not isinstance(raw, Mapping):
        raise ValueError(f"expected product object, got {type(raw).__name__}")

    raw_code = R.coerce_int(raw.get("code"))
    product_id = str(raw_code) if raw_code is not None and raw_code > 0 else ""
    title = _clean_text(raw.get("title"))

    specs, brand, mpn = _extract_properties(raw)
    in_stock, supply_on_order, supply_days = parse_stock(raw)
    prices = resolve_prices(raw, in_stock=in_stock)
    rating, review_count = parse_rating(raw.get("rating"), raw.get("review_count"))

    unit = _clean_text(raw.get("unit_title"))
    alt_unit = _clean_text(raw.get("unit_title_alt")) if raw.get("has_alt_unit") is True else ""

    row = {
        "product_id": product_id,
        "title": title,
        "brand": brand,
        "mpn": mpn,
        "price_rub": prices["price_rub"],
        "card_price_rub": prices["card_price_rub"],
        "old_price_rub": prices["old_price_rub"],
        "discount_percent": prices["discount_percent"],
        "unit": unit,
        "alt_unit": alt_unit,
        "alt_unit_price_rub": prices["alt_unit_price_rub"],
        "alt_unit_card_price_rub": prices["alt_unit_card_price_rub"],
        "in_stock": in_stock,
        "supply_on_order": supply_on_order,
        "supply_days": supply_days,
        "rating": rating,
        "review_count": review_count,
        "url": product_url(product_id),
        "image": image_url(raw.get("cover_image"), raw.get("images")),
    }
    return row, specs, prices["warnings"]


# START_CONTRACT: parse_search_payload
# PURPOSE: Parse GET api.petrovich.ru/catalog/v5/search-d JSON envelope into items and pagination metadata.
# INPUTS: Decoded JSON object from Petrovich search-d endpoint.
# OUTPUTS: Dict with items, total_available, and parser_warnings.
# SIDE_EFFECTS: Raises ValueError on structural drift (missing state/data or non-object rows).
# END_CONTRACT: parse_search_payload
def parse_search_payload(payload: Any) -> dict[str, Any]:
    """Parse ``GET /catalog/v5/search-d`` JSON response."""
    if not isinstance(payload, Mapping):
        raise ValueError(f"search payload must be a JSON object, got {type(payload).__name__}")
    data = payload.get("data")
    if not isinstance(data, Mapping) or "products" not in data:
        raise ValueError("search payload is missing required 'data.products'")

    raw_products = data.get("products")
    if raw_products is None:
        raw_list: list[Any] = []
    elif isinstance(raw_products, list):
        raw_list = raw_products
    else:
        raise ValueError(f"search data.products must be a list or null, got {type(raw_products).__name__}")

    items: list[dict[str, Any]] = []
    parser_warnings: list[str] = []
    skipped = 0
    for entry in raw_list:
        if not isinstance(entry, Mapping):
            skipped += 1
            continue
        row, _specs, row_warnings = parse_product_row(entry)
        items.append(row)
        parser_warnings.extend(row_warnings)

    if skipped:
        parser_warnings.append(f"malformed_rows: skipped {skipped} non-object item(s) in products[]")
    if raw_list and not items:
        raise ValueError("every entry in search data.products[] was a non-object")
    if items and all(not (item["product_id"] or item["title"]) for item in items):
        raise ValueError("search data.products[] items carry neither code nor title")

    pagination = data.get("pagination")
    total_available: int | None = None
    if isinstance(pagination, Mapping):
        total = R.coerce_int(pagination.get("total"))
        if total is not None and total >= 0:
            total_available = total
    elif raw_products is None:
        total_available = 0

    return {
        "items": items,
        "total_available": total_available,
        "parser_warnings": parser_warnings,
    }


# START_CONTRACT: parse_card_payload
# PURPOSE: Parse GET api.petrovich.ru/catalog/v5/products/{code} JSON and verify requested product identity.
# INPUTS: Decoded JSON object and validated numeric requested_id.
# OUTPUTS: Dict with normalized card fields, specs, category_path, description, and parser_warnings.
# SIDE_EFFECTS: Raises ValueError on structural drift or product code mismatch.
# END_CONTRACT: parse_card_payload
def parse_card_payload(payload: Any, *, requested_id: str) -> dict[str, Any]:
    """Parse ``GET /catalog/v5/products/{code}`` JSON response."""
    if not isinstance(payload, Mapping):
        raise ValueError(f"card payload must be a JSON object, got {type(payload).__name__}")
    data = payload.get("data")
    if not isinstance(data, Mapping) or not isinstance(data.get("product"), Mapping):
        raise ValueError("card payload is missing required 'data.product' object")
    raw = data["product"]

    row, specs, price_warnings = parse_product_row(raw)
    if not row["product_id"]:
        raise ValueError("card payload carries no valid numeric product code")
    if row["product_id"] != requested_id:
        raise ValueError(f"card code mismatch: requested {requested_id}, got {row['product_id']}")
    if not row["title"]:
        raise ValueError(f"card payload for code={requested_id} carries no product title")

    row.update(
        {
            "weight_kg": _parse_positive_float(raw.get("weight")),
            "category_path": _extract_category_path(raw),
            "description": _extract_description(raw),
            "specs": specs,
            "parser_warnings": price_warnings,
        }
    )
    return row


def looks_like_challenge(body: str) -> bool:
    """True when a non-JSON response looks like a Qrator or WAF challenge wall."""
    if not isinstance(body, str) or not body.strip():
        return False
    lower = body[:16_000].lower()
    return any(marker in lower for marker in _CHALLENGE_MARKERS)


# END_BLOCK_PAYLOAD_PARSERS
