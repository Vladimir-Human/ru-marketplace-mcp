"""Pure GraphQL JSON parser and input validator for Metro Russia (online.metro-cc.ru).

No network, no asyncio, no FastMCP — pure functions tested directly against
trimmed real captures from ``https://supergraph.metro-cc.ru/graphql``.

Key Metro grocery data-truth rules encoded here (verified live 2026-12-03):
  1. **Single-unit vs wholesale tiers («от N шт» / «от N кг»):**
     ``price_rub`` is ALWAYS the single-unit online price (``prices.price``) and
     NEVER carries a wholesale tier from ``levels`` / ``online_levels`` or an
     in-store-only price from ``prices.offline``. Conditional bulk tiers live
     exclusively in ``wholesale_tiers`` and ``wholesale_price_rub`` /
     ``wholesale_min_qty``.
  2. **Weighed pack vs per-kg unit price:**
     For weighed products (``packing.type == "кг"``, e.g. cheese ``~400г`` with
     ``packing.size = 0.4``), Metro quotes the single-piece checkout price in
     ``prices.price`` (507.6 ₽) and the per-kg rate in
     ``prices_per_unit.price`` (1269 ₽/kg). Wholesale ``levels`` and ``offline``
     prices on weighed products are per-kg and tagged ``price_unit="per_kg"``.
  3. **Zero / missing / out-of-stock prices:** coerced strictly via
     ``mcp_core.resilience.coerce_price``; unavailable or zero-stock entries
     yield ``price_rub=None``, never ``0``.
  4. **Zero personal data:** reviews never read or expose ``phone``,
     ``user_name``, or ``partner_name`` (R-NO-PERSONAL-DATA).
"""
# START_MODULE_CONTRACT
# PURPOSE: Validate Metro article/slug/URL inputs and parse Supergraph GraphQL payloads purely offline.
# SCOPE: Page-host validation (excluding fetch-only supergraph/api hosts), price/tier/unit separation, review parsing; no I/O.
# DEPENDS: stdlib collections.abc,math,re,typing,urllib.parse; mcp_core.kit, mcp_core.resilience; models_output.
# LINKS: M-METRO-PARSER; M-METRO; M-KIT; M-RESILIENCE; R-NO-FABRICATION; R-NO-PERSONAL-DATA; R-NAV-HOSTS.invariant.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# extract_item: Validate a positive Metro article number, slug, or online.metro-cc.ru /products/<slug> URL.
# card_url: Build canonical https://online.metro-cc.ru/products/<slug> URL.
# parse_pack_measure: Extract unambiguous packaged weight_g or volume_ml from Metro titles.
# parse_search_payload: Keep the store on the priced stock row with search offers for basket verification.
# parse_card_payload: Parse GraphQL filtered single-product response into MetroCardResponse fields.
# without_stock_quote: Keep product facts and private store evidence, not a different store’s quote.
# END_MODULE_MAP

from __future__ import annotations

import math
import re
import urllib.parse
from collections.abc import Mapping
from typing import Any

from mcp_core import resilience as R
from mcp_core.kit import page_link, url_on_hosts

from metro_connector.models_output import (
    MetroPriceTierOut,
    MetroProductOut,
    MetroReviewOut,
    MetroSpecOut,
)

SITE_BASE = "https://online.metro-cc.ru"
GRAPHQL_URL = "https://supergraph.metro-cc.ru/graphql"
PAGE_ALLOWED_HOSTS: tuple[str, ...] = ("online.metro-cc.ru", "www.metro-cc.ru", "metro-cc.ru")
IMAGE_HOSTS: tuple[str, ...] = ("cdn.metro-cc.ru", "online.metro-cc.ru", "www.metro-cc.ru", "metro-cc.ru")

SORT_OPTIONS: dict[str, str] = {
    "relevance": "relevance",
    "price_asc": "priceAsc",
    "priceasc": "priceAsc",
    "price_desc": "priceDesc",
    "pricedesc": "priceDesc",
    "popularity": "popularity",
    "discount": "discountDesc",
    "discount_desc": "discountDesc",
    "discountdesc": "discountDesc",
    "rating": "rating",
    "name": "name",
}

_ARTICLE_RE = re.compile(r"^[1-9]\d{0,12}$")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,180}$")
_PRODUCT_PATH_RE = re.compile(r"^/products/([a-z0-9][a-z0-9_-]{0,180})/?$", re.IGNORECASE)
_RESERVED_SLUGS: frozenset[str] = frozenset(
    {"api", "cart", "category", "checkout", "graphql", "login", "products", "search", "stores"}
)
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_WS_RE = re.compile(r"\s+")

_PACK_MEASURE_RE = re.compile(
    r"(?<!\d)(?<!x\s)(?<!х\s)~?\s*(\d+(?:[.,]\d{1,3})?)\s*(кг|г|гр|л|мл)(?![а-яa-z0-9%])",
    re.IGNORECASE,
)
_MULTIPACK_RE = re.compile(r"\d+\s*[xх×*]\s*\d+", re.IGNORECASE)
_COUNT_BEFORE_MEASURE = re.compile(r"\d+\s*(?:[а-яё]{1,12}\.?\s+)?по\s+$", re.IGNORECASE)
_COUNT_AFTER_MEASURE = re.compile(r"\.?\s*[xх×*]\s*\d+", re.IGNORECASE)
_PACK_TOTAL = re.compile(r"\b(?:всего|итого|общий вес|общая масса|общий объ[её]м|масса нетто)\s*:?\s*$", re.IGNORECASE)


# START_BLOCK_INPUT_VALIDATION


def _valid_url_host_port(parsed: urllib.parse.SplitResult) -> bool:
    if parsed.username is not None or parsed.password is not None:
        return False
    host = parsed.hostname or ""
    if not host or host.startswith(".") or host.endswith(".") or ".." in host:
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    scheme = (parsed.scheme or "https").lower()
    if scheme == "https":
        return port in (None, 443)
    if scheme == "http":
        return port in (None, 80)
    return False


def extract_item(item_id_or_url: str) -> tuple[str, str] | None:
    """Validate a Metro article id, product slug, or online.metro-cc.ru /products/<slug> URL.

    Returns ``("article", article_str)``, ``("slug", slug_str)``, or ``None``
    when the input is malformed, off-host, or points to a fetch-only API host.
    """
    raw = (item_id_or_url or "").strip()
    if not raw or "\\" in raw or _CONTROL_RE.search(raw):
        return None
    if _ARTICLE_RE.fullmatch(raw):
        return ("article", raw)
    low = raw.lower()
    if _SLUG_RE.fullmatch(low):
        if set(low) == {"0"} or low in _RESERVED_SLUGS:
            return None
        return ("slug", low)
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return None
    if raw.startswith("/") and not raw.startswith("//"):
        path = parts.path
    elif url_on_hosts(raw, PAGE_ALLOWED_HOSTS, allow_schemeless=True):
        parsed = parts if parts.scheme else urllib.parse.urlsplit("https://" + raw)
        if not _valid_url_host_port(parsed):
            return None
        path = parsed.path
    else:
        return None
    if ".." in path or "\\" in path:
        return None
    match = _PRODUCT_PATH_RE.fullmatch(path)
    if not match:
        return None
    slug = match.group(1).lower()
    if set(slug) == {"0"} or slug in _RESERVED_SLUGS:
        return None
    return ("slug", slug)


def card_url(slug: str) -> str:
    """Canonical Metro product page URL for an already-validated slug."""
    return f"{SITE_BASE}/products/{slug}"


def normalize_sort(sort: str) -> str | None:
    """Map caller sort token to Metro GraphQL Sort enum, or None when unsupported."""
    return SORT_OPTIONS.get((sort or "").strip().lower())


# END_BLOCK_INPUT_VALIDATION
# START_BLOCK_NORMALIZERS


def _as_mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _clean_str(value: Any, *, max_len: int = 500) -> str:
    if not isinstance(value, str):
        return ""
    return _WS_RE.sub(" ", value).strip()[:max_len]


def _scalar_str(value: Any, *, max_len: int = 300) -> str:
    """Extract a clean scalar string without ever leaking Python container repr()."""
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, str):
        return _clean_str(value, max_len=max_len)
    if isinstance(value, int):
        return str(value)[:max_len]
    if isinstance(value, float):
        return (f"{value:g}" if math.isfinite(value) else "")[:max_len]
    if isinstance(value, list):
        flattened = R.flatten_text(value)
        return _clean_str(flattened, max_len=max_len) if flattened else ""
    return ""


def _coerce_nonneg_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return round(num, 4) if math.isfinite(num) and num >= 0 else None
    if isinstance(value, str):
        try:
            num = float(value.strip().replace(",", "."))
        except ValueError:
            return None
        return round(num, 4) if math.isfinite(num) and num >= 0 else None
    return None


def _coerce_pos_float(value: Any) -> float | None:
    num = _coerce_nonneg_float(value)
    return num if (num is not None and num > 0) else None


def _safe_image_url(images: Any) -> str:
    if not isinstance(images, list) or not images:
        return ""
    for candidate in images:
        if isinstance(candidate, str) and candidate.strip():
            linked = page_link(candidate.strip(), SITE_BASE, IMAGE_HOSTS)
            if linked:
                return linked
    return ""


def parse_pack_measure(text: str) -> tuple[int | None, int | None]:
    """Extract unambiguous ``(weight_g, volume_ml)`` from a Metro product title."""
    cleaned = _clean_str(text, max_len=300)
    if not cleaned or _MULTIPACK_RE.search(cleaned):
        return None, None
    matches = list(_PACK_MEASURE_RE.finditer(cleaned))
    if not matches:
        return None, None
    # A component in “125 г × 2” or “2 пачки по 125 г” is not the sale unit.
    # Keep a separately stated total, but never add or multiply ambiguous pack measures here.
    standalone = [
        m
        for m in matches
        if not _COUNT_BEFORE_MEASURE.search(cleaned[: m.start(1)]) and not _COUNT_AFTER_MEASURE.match(cleaned, m.end())
    ]
    if len(standalone) != len(matches):
        if len(standalone) != 1 or len(matches) != 2:
            return None, None
        total = standalone[0]
        # “250 г (2 пачки по 125 г)” or “125 г × 2, всего 250 г”, not the weight of a gift.
        breakdown = total is matches[0] and cleaned[total.end() :].lstrip().startswith("(")
        if not breakdown and not _PACK_TOTAL.search(cleaned[: total.start(1)]):
            return None, None
    last = standalone[-1]
    unit = last.group(2).lower()
    try:
        amount = float(last.group(1).replace(",", "."))
    except ValueError:
        return None, None
    if not math.isfinite(amount) or amount <= 0:
        return None, None
    if unit == "кг":
        grams = round(amount * 1000)
        return (grams if 1 <= grams <= 100_000 else None), None
    if unit in ("г", "гр"):
        grams = round(amount)
        return (grams if 1 <= grams <= 100_000 else None), None
    if unit == "л":
        ml = round(amount * 1000)
        return None, (ml if 1 <= ml <= 100_000 else None)
    if unit == "мл":
        ml = round(amount)
        return None, (ml if 1 <= ml <= 100_000 else None)
    return None, None


def _parse_wholesale_tiers(
    prices: Mapping[str, Any],
    *,
    is_weighed: bool,
) -> tuple[list[MetroPriceTierOut], float | None, float | None, str, str]:
    """Parse Metro online_levels and in-store TC levels strictly separate from single-unit price."""
    tier_unit = "per_kg" if is_weighed else "per_item"
    tiers: list[MetroPriceTierOut] = []

    for key, channel in (("online_levels", "online"), ("levels", "in_store")):
        raw_levels = prices.get(key)
        if not isinstance(raw_levels, list):
            continue
        for entry in raw_levels:
            if not isinstance(entry, Mapping):
                continue
            qty = _coerce_pos_float(entry.get("count"))
            price = R.coerce_price(entry.get("price"))
            if qty is None or price is None:
                continue
            if not is_weighed and qty < 2.0:
                continue
            disc = R.coerce_price(entry.get("discount"))
            if disc is not None and disc >= 100.0:
                disc = None
            tiers.append(
                MetroPriceTierOut(
                    min_qty=qty,
                    price_rub=price,
                    channel=channel,
                    price_unit=tier_unit,
                    discount_percent=disc,
                )
            )

    if not tiers:
        return [], None, None, "", ""

    online = [t for t in tiers if t.channel == "online"]
    pool = online if online else tiers
    best = min(pool, key=lambda t: (t.price_rub, t.min_qty))
    return tiers, best.price_rub, best.min_qty, best.channel, best.price_unit


def _empty_stock_prices(
    *,
    unit: str,
    pack_size: float | None,
    price_unit: str,
    weight_g: int | None,
    volume_ml: int | None,
    in_stock: bool | None,
    stock_qty: float | None = None,
    availability: str = "",
    cashback_percent: float | None = None,
    vat_percent: int | None = None,
) -> dict[str, Any]:
    return {
        "price_rub": None,
        "old_price_rub": None,
        "discount_percent": None,
        "is_promo": False,
        "offline_price_rub": None,
        "offline_price_unit": "",
        "wholesale_price_rub": None,
        "wholesale_min_qty": None,
        "wholesale_channel": "",
        "wholesale_price_unit": "",
        "wholesale_tiers": [],
        "cashback_percent": cashback_percent,
        "vat_percent": vat_percent,
        "unit": unit,
        "pack_size": pack_size,
        "price_unit": price_unit,
        "weight_g": weight_g,
        "volume_ml": volume_ml,
        "unit_price_rub": None,
        "unit_price_basis": "",
        "in_stock": in_stock,
        "stock_qty": stock_qty,
        "availability": availability,
    }


def _parse_stock_and_prices(
    raw: Mapping[str, Any],
    *,
    title: str,
    search_listing: bool,
) -> dict[str, Any]:
    """Parse stock, single-unit online price, offline TC price, wholesale tiers, and unit price."""
    packing = _as_mapping(raw.get("packing"))
    unit = _clean_str(packing.get("type"), max_len=32).lower()
    pack_size = _coerce_pos_float(packing.get("size"))
    is_weighed = unit == "кг"

    if is_weighed:
        price_unit = "per_kg" if (pack_size is None or abs(pack_size - 1.0) < 1e-6) else "per_pack"
        weight_g: int | None = round(pack_size * 1000) if (pack_size is not None and pack_size <= 100.0) else None
        volume_ml: int | None = None
    else:
        price_unit = "per_item" if unit else ""
        weight_g, volume_ml = parse_pack_measure(title)

    stocks = raw.get("stocks")
    stock: Mapping[str, Any] | None = None
    if isinstance(stocks, list):
        for entry in stocks:
            if isinstance(entry, Mapping):
                stock = entry
                break

    if stock is None:
        return _empty_stock_prices(
            unit=unit,
            pack_size=pack_size,
            price_unit=price_unit,
            weight_g=weight_g,
            volume_ml=volume_ml,
            in_stock=False if isinstance(stocks, list) else None,
        )

    qty = _coerce_nonneg_float(stock.get("value"))
    eshop_avail = stock.get("eshop_availability")
    avail_text = _clean_str(stock.get("text"), max_len=80)
    if eshop_avail is False or (qty is not None and qty <= 0):
        in_stock: bool | None = False
    elif (eshop_avail is True and (qty is None or qty > 0)) or (qty is not None and qty > 0):
        in_stock = True
    else:
        in_stock = None

    cashback_pct = R.coerce_price(stock.get("cashback_percentage"))
    if cashback_pct is not None and cashback_pct > 100.0:
        cashback_pct = None
    vat_pct = R.coerce_int(stock.get("vat"))
    if vat_pct is not None and not (0 <= vat_pct <= 100):
        vat_pct = None

    quoted_store_id = R.coerce_int(stock.get("store_id"))
    if in_stock is False:
        unavailable = _empty_stock_prices(
            unit=unit,
            pack_size=pack_size,
            price_unit=price_unit,
            weight_g=weight_g,
            volume_ml=volume_ml,
            in_stock=False,
            stock_qty=qty,
            availability=avail_text,
            cashback_percent=None,
            vat_percent=vat_pct,
        )
        # A card must not attribute another store’s out-of-stock status to the requested one.
        if not search_listing:
            unavailable["quoted_store_id"] = quoted_store_id
        return unavailable

    prices = _as_mapping(stock.get("prices"))
    per_unit_obj = _as_mapping(stock.get("prices_per_unit"))
    price_rub = R.coerce_price(prices.get("price"))
    raw_old = R.coerce_price(prices.get("old_price"))
    old_price_rub = raw_old if (raw_old is not None and price_rub is not None and raw_old > price_rub) else None
    raw_disc = R.coerce_price(prices.get("discount"))
    discount_percent = raw_disc if (old_price_rub is not None and raw_disc is not None and raw_disc < 100.0) else None
    is_promo = bool(prices.get("is_promo") is True)
    # Keep an explicit search denial on this same priced stock row. A missing flag,
    # including after public serialization, must never end a watched promotion.
    evidence = {}
    if search_listing and prices.get("is_promo") is False and price_rub is not None and in_stock is True:
        old, discount = prices.get("old_price"), prices.get("discount")
        # JSON booleans are not numeric zeroes in either price field.
        regular = (old is None or (type(old) in (int, float) and old in (0, price_rub))) and (
            discount is None or (type(discount) in (int, float) and discount == 0)
        )
        evidence["promo_denial"] = "confirmed" if regular else "conflicting"

    offline = _as_mapping(prices.get("offline"))
    offline_price_rub = R.coerce_price(offline.get("price"))
    offline_price_unit = ("per_kg" if is_weighed else "per_item") if offline_price_rub is not None else ""

    tiers, ws_price, ws_qty, ws_channel, ws_unit = _parse_wholesale_tiers(prices, is_weighed=is_weighed)

    unit_price_rub: float | None = None
    unit_price_basis = ""
    if is_weighed:
        per_kg = R.coerce_price(per_unit_obj.get("price"))
        if per_kg is not None:
            unit_price_rub = round(per_kg, 2)
            unit_price_basis = "per_kg"
        elif price_rub is not None and pack_size is not None and pack_size > 0:
            unit_price_rub = round(price_rub / pack_size, 2)
            unit_price_basis = "per_kg"
    elif price_rub is not None:
        if volume_ml is not None and volume_ml > 0:
            unit_price_rub = round(price_rub * 1000.0 / volume_ml, 2)
            unit_price_basis = "per_l"
        elif weight_g is not None and weight_g > 0:
            unit_price_rub = round(price_rub * 1000.0 / weight_g, 2)
            unit_price_basis = "per_kg"

    return {
        "quoted_store_id": quoted_store_id,
        **evidence,
        "price_rub": price_rub,
        "old_price_rub": old_price_rub,
        "discount_percent": discount_percent,
        "is_promo": is_promo,
        "offline_price_rub": offline_price_rub,
        "offline_price_unit": offline_price_unit,
        "wholesale_price_rub": ws_price,
        "wholesale_min_qty": ws_qty,
        "wholesale_channel": ws_channel,
        "wholesale_price_unit": ws_unit,
        "wholesale_tiers": tiers,
        "cashback_percent": cashback_pct,
        "vat_percent": vat_pct,
        "unit": unit,
        "pack_size": pack_size,
        "price_unit": price_unit,
        "weight_g": weight_g,
        "volume_ml": volume_ml,
        "unit_price_rub": unit_price_rub,
        "unit_price_basis": unit_price_basis,
        "in_stock": in_stock,
        "stock_qty": qty,
        "availability": avail_text,
    }


def _parse_rating(raw_rating: Any) -> float | None:
    rating = R.coerce_rating(raw_rating)
    if rating is not None and rating <= 0:
        return None
    return rating


def _parse_slug(raw: Mapping[str, Any]) -> str:
    raw_slug = raw.get("slug")
    slug = raw_slug.strip().lower() if isinstance(raw_slug, str) else ""
    if _SLUG_RE.fullmatch(slug) and set(slug) != {"0"} and slug not in _RESERVED_SLUGS:
        return slug
    raw_url = raw.get("url")
    url_raw = raw_url.strip() if isinstance(raw_url, str) else ""
    if url_raw.startswith("/products/"):
        extracted = extract_item(url_raw)
        if extracted and extracted[0] == "slug":
            return extracted[1]
    return ""


def _parse_reviews(raw: Mapping[str, Any]) -> tuple[int | None, int | None, list[MetroReviewOut]]:
    block = raw.get("Reviews")
    if not isinstance(block, Mapping):
        return None, None, []
    rating_count = R.coerce_int(block.get("total"))
    if rating_count is not None and rating_count < 0:
        rating_count = None
    review_count = R.coerce_int(block.get("totalReviews"))
    if review_count is not None and review_count < 0:
        review_count = None

    reviews: list[MetroReviewOut] = []
    raw_list = block.get("reviews")
    if isinstance(raw_list, list):
        for entry in raw_list[:5]:
            if not isinstance(entry, Mapping):
                continue
            rid = R.coerce_int(entry.get("id"))
            text = _clean_str(entry.get("review"), max_len=600)
            reply = _clean_str(entry.get("admin_answer"), max_len=400)
            r_score = _parse_rating(entry.get("rating"))
            created = _clean_str(entry.get("created_at"), max_len=40)
            if text or r_score is not None:
                reviews.append(
                    MetroReviewOut(
                        review_id=str(rid) if rid is not None and rid > 0 else "",
                        rating=r_score,
                        text=text,
                        reply=reply,
                        created_at=created,
                    )
                )
    return rating_count, review_count, reviews


# END_BLOCK_NORMALIZERS
# START_BLOCK_PARSERS


def _parse_search_item(raw: Mapping[str, Any]) -> MetroProductOut | None:
    title = _clean_str(raw.get("name"), max_len=300)
    slug = _parse_slug(raw)
    article_int = R.coerce_int(raw.get("article"))
    article = str(article_int) if article_int is not None and article_int > 0 else ""
    if not title and not slug and not article:
        return None

    pid_int = R.coerce_int(raw.get("id"))
    mfg = raw.get("manufacturer")
    brand = _clean_str(mfg.get("name"), max_len=120) if isinstance(mfg, Mapping) else ""
    sp = _parse_stock_and_prices(raw, title=title, search_listing=True)

    return MetroProductOut(
        product_id=str(pid_int) if pid_int is not None and pid_int > 0 else "",
        article=article,
        slug=slug,
        title=title,
        brand=brand,
        rating=_parse_rating(raw.get("rating")),
        url=card_url(slug) if slug else "",
        image=_safe_image_url(raw.get("images")),
        **sp,
    )


def parse_search_payload(payload: Any) -> dict[str, Any]:
    """Parse Metro GraphQL ``search.products`` response into ``{"status", "total", "items"}``.

    ``status`` is ``"ok"``, ``"empty"``, or ``"drift"``.
    """
    if not isinstance(payload, Mapping):
        return {"status": "drift", "total": None, "items": []}
    if payload.get("errors"):
        return {"status": "drift", "total": None, "items": []}
    data = payload.get("data")
    if not isinstance(data, Mapping):
        return {"status": "drift", "total": None, "items": []}
    search = data.get("search")
    if not isinstance(search, Mapping):
        return {"status": "drift", "total": None, "items": []}
    products_block = search.get("products")
    if not isinstance(products_block, Mapping):
        return {"status": "drift", "total": None, "items": []}
    raw_list = products_block.get("products")
    if not isinstance(raw_list, list):
        return {"status": "drift", "total": None, "items": []}

    total = R.coerce_int(products_block.get("total"))
    if total is not None and total < 0:
        total = None
    if not raw_list:
        return {"status": "empty", "total": total if total is not None else 0, "items": []}

    items: list[MetroProductOut] = []
    for entry in raw_list:
        if isinstance(entry, Mapping):
            parsed = _parse_search_item(entry)
            if parsed is not None:
                items.append(parsed)
    if not items:
        return {"status": "drift", "total": total, "items": []}
    return {"status": "ok", "total": total if total is not None else len(items), "items": items}


def _matches_expected(raw: Mapping[str, Any], expected_field: str, expected_value: str) -> bool:
    if not expected_field or not expected_value:
        return True
    exp = expected_value.strip().lower()
    if expected_field == "article":
        article_int = R.coerce_int(raw.get("article"))
        return article_int is not None and article_int > 0 and str(article_int) == exp
    if expected_field == "slug":
        return _parse_slug(raw) == exp
    return False


def parse_card_payload(
    payload: Any,
    *,
    expected_field: str = "",
    expected_value: str = "",
) -> dict[str, Any]:
    """Parse Metro GraphQL filtered single-product payload into ``{"status", "card"}``.

    ``status`` is ``"ok"``, ``"not_found"``, or ``"drift"``.
    """
    if not isinstance(payload, Mapping) or payload.get("errors"):
        return {"status": "drift", "card": None}
    data = payload.get("data")
    if not isinstance(data, Mapping):
        return {"status": "drift", "card": None}
    search = data.get("search")
    if not isinstance(search, Mapping):
        return {"status": "drift", "card": None}
    products_block = search.get("products")
    if not isinstance(products_block, Mapping):
        return {"status": "drift", "card": None}
    raw_list = products_block.get("products")
    if not isinstance(raw_list, list):
        return {"status": "drift", "card": None}
    if not raw_list:
        return {"status": "not_found", "card": None}

    raw: Mapping[str, Any] | None = None
    if expected_field and expected_value:
        for candidate in raw_list:
            if isinstance(candidate, Mapping) and _matches_expected(candidate, expected_field, expected_value):
                raw = candidate
                break
        if raw is None:
            return {"status": "drift", "card": None}
    else:
        first = raw_list[0]
        if not isinstance(first, Mapping):
            return {"status": "drift", "card": None}
        raw = first
    title = _clean_str(raw.get("name"), max_len=300)
    slug = _parse_slug(raw)
    article_int = R.coerce_int(raw.get("article"))
    article = str(article_int) if article_int is not None and article_int > 0 else ""
    if not title or (not slug and not article):
        return {"status": "drift", "card": None}

    pid_int = R.coerce_int(raw.get("id"))
    mfg = raw.get("manufacturer")
    brand = _clean_str(mfg.get("name"), max_len=120) if isinstance(mfg, Mapping) else ""
    cat = raw.get("category")
    category = _clean_str(cat.get("name"), max_len=120) if isinstance(cat, Mapping) else ""
    sp = _parse_stock_and_prices(raw, title=title, search_listing=False)

    specs: list[MetroSpecOut] = []
    raw_attrs = raw.get("attributes")
    if isinstance(raw_attrs, list):
        for entry in raw_attrs:
            if len(specs) >= 40:
                break
            if not isinstance(entry, Mapping):
                continue
            label = _clean_str(entry.get("name"), max_len=120)
            val = _clean_str(entry.get("text"), max_len=300)
            if label and val:
                specs.append(MetroSpecOut(label=label, value=val))

    barcodes: list[str] = []
    raw_bc = raw.get("barcodes")
    if isinstance(raw_bc, list):
        for bc in raw_bc[:10]:
            cleaned = _scalar_str(bc, max_len=40)
            if cleaned and cleaned not in barcodes:
                barcodes.append(cleaned)

    rating_count, review_count, reviews = _parse_reviews(raw)
    rating = _parse_rating(raw.get("rating"))
    if rating is None and isinstance(raw.get("Reviews"), Mapping):
        rev_rating = raw["Reviews"].get("rating")
        if isinstance(rev_rating, Mapping):
            rating = _parse_rating(rev_rating.get("avg"))

    return {
        "status": "ok",
        "card": {
            "product_id": str(pid_int) if pid_int is not None and pid_int > 0 else "",
            "article": article,
            "slug": slug,
            "title": title,
            "brand": brand,
            "category": category,
            "description": _clean_str(raw.get("description"), max_len=1200),
            "barcodes": barcodes,
            "rating": rating,
            "rating_count": rating_count,
            "review_count": review_count,
            "reviews": reviews,
            "specs": specs,
            "url": card_url(slug) if slug else "",
            "image": _safe_image_url(raw.get("images")),
            **sp,
        },
    }


def without_stock_quote(card: dict[str, Any]) -> dict[str, Any]:
    """Discard store-specific amounts and availability, retaining the product and quoted node."""
    return {
        **card,
        **_empty_stock_prices(
            unit=card["unit"],
            pack_size=card["pack_size"],
            price_unit=card["price_unit"],
            weight_g=card["weight_g"],
            volume_ml=card["volume_ml"],
            in_stock=None,
        ),
    }


# END_BLOCK_PARSERS
