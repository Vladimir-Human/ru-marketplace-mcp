"""Pure JSON parser and input validator for Auchan (auchan.ru) /v1/ APIs.

No network, no asyncio, no FastMCP — pure functions tested directly against
trimmed real captures so upstream schema drift surfaces offline.

Key grocery data-truth rules encoded here (verified live 2026-12-03):
  1. **Loyalty-card separation («Карта АШАН»):** when ``discount.is_pl_discount``
     is ``True``, upstream puts the loyalty-card price in ``price.value`` and the
     everyday non-card price in ``oldPrice.value``. This parser keeps the
     non-card price in ``price_rub`` (or ``price_per_100g_rub``) and places the
     card price in ``card_price_rub`` (or ``card_price_per_100g_rub``). When a
     loyalty-discounted item lacks ``oldPrice``, ``price_rub`` stays ``None``.
  2. **Per-100g deli pricing guard:** weighed deli goods quoted with
     ``price.per == "weight_100g"`` NEVER populate ``price_rub`` so a 100g slice
     cannot masquerade as a whole package; they populate ``price_per_100g_rub``
     and normalized per-kg ``unit_price_rub``.
  3. **Zero / missing / out-of-stock prices:** coerced strictly via
     ``mcp_core.resilience.coerce_price``; inactive or out-of-stock listings
     yield ``price_rub=None``, never ``0``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Validate Auchan slugs/URLs and parse /v1/search and /v1/catalog/product-detail JSON purely offline.
# SCOPE: Host/shape validation, WAF detection, grocery price/card/unit separation, weight/volume parsing; no I/O.
# DEPENDS: stdlib collections.abc,math,re,typing,urllib.parse; mcp_core.kit, mcp_core.resilience; models_output.
# LINKS: M-AUCHAN-PARSER; M-AUCHAN; M-KIT; M-RESILIENCE; R-NO-FABRICATION; R-INPUT-TRUST; R-NAV-HOSTS.invariant.
#        R-AUCHAN-CONNECTOR.prices; R-COMPARE-BASKET.lines.
# KEYWORDS: range endpoints, package_display, net volume, conflicting labels.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# extract_slug: Host- and shape-validate a bare Auchan product slug or www.auchan.ru /product/<slug>/ URL.
# card_url: Build canonical https://www.auchan.ru/product/<slug>/ URL.
# looks_like_waf: Detect Qrator/WAF HTML block walls distinct from JSON API payloads.
# _pack_evidence: Distinguish a missing size from a range, bound or conflicting measures.
# parse_pack_measure: Extract unambiguous net weight_g or volume_ml from package_display or title.
# parse_search_payload: Preserve stock.storeId independently of the merchant selection (R-GROCERY-LOCATION.evidence).
# parse_card_payload: Parse GET /v1/catalog/product-detail JSON into AuchanCardResponse fields.
# END_MODULE_MAP

from __future__ import annotations

import math
import re
import urllib.parse
from collections.abc import Mapping
from typing import Any

from mcp_core import resilience as R
from mcp_core.kit import page_link, url_on_hosts

from auchan_connector.models_output import (
    AuchanNutritionOut,
    AuchanProductOut,
    AuchanSpecOut,
)

SITE_BASE = "https://www.auchan.ru"
ALLOWED_HOSTS: tuple[str, ...] = ("www.auchan.ru", "auchan.ru")
IMAGE_HOSTS: tuple[str, ...] = ("www.auchan.ru", "auchan.ru")

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,180}$")
_PRODUCT_PATH_RE = re.compile(r"^/product/([a-z0-9][a-z0-9_-]{0,180})/?$", re.IGNORECASE)
_RESERVED_SLUGS: frozenset[str] = frozenset(
    {"api", "cart", "catalog", "checkout", "favorite", "login", "product", "regions", "search", "shops", "v1", "v2"}
)
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_WS_RE = re.compile(r"\s+")

_WAF_MARKERS: tuple[str, ...] = (
    "/__qrator/",
    "qrator",
    "доступ к сайту www.auchan.ru запрещен",
    "ddos-guard",
    "cf-browser-verification",
    "smartcaptcha",
    "just a moment...",
)

# Unambiguous single-pack weight/volume tokens (never matches multi-packs like "6 x 1 л" or "%" fat).
_PACK_MEASURE_RE = re.compile(
    r"(?<!\d)(?<!x\s)(?<!х\s)(\d+(?:[.,]\d{1,3})?)\s*(кг|г|гр|л|мл)(?![а-яa-z0-9%])",
    re.IGNORECASE,
)
# A part (2 × 500 мл or 500 мл × 2) is not evidence against a separately stated 1 л total.
_MULTIPACK_RE = re.compile(r"\d+\s*(?:(?:кг|г|гр|л|мл)\.?\s*)?[xх×*]\s*\d+", re.IGNORECASE)
_UNCERTAIN_BEFORE = re.compile(
    r"(?:\d\s*(?:[-–—/…]|\.{2,})|[≈~<>≤≥]|\b(?:от|до|около|примерно|приблизительно|ориентировочно|"
    r"менее|более|меньше|больше))\s*$",
    re.IGNORECASE,
)
_UNCERTAIN_AFTER = re.compile(r"^\.?\s*и\s+(?:выше|ниже|более|менее|больше|меньше)\b", re.IGNORECASE)

_PER_UNIT_MAP: dict[str, tuple[str, str]] = {
    "item": ("per_item", "шт"),
    "weight_kg": ("per_kg", "кг"),
    "weight_100g": ("per_100g", "100г"),
}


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


def extract_slug(slug_or_url: str) -> str | None:
    """Validate and return a lowercase Auchan product slug, or None if invalid/off-host."""
    raw = (slug_or_url or "").strip()
    if not raw or "\\" in raw or _CONTROL_RE.search(raw):
        return None
    low = raw.lower()
    if _SLUG_RE.fullmatch(low):
        if set(low) == {"0"} or low in _RESERVED_SLUGS:
            return None
        return low
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return None
    if raw.startswith("/") and not raw.startswith("//"):
        path = parts.path
    elif url_on_hosts(raw, ALLOWED_HOSTS, allow_schemeless=True):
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
    return slug


def card_url(slug: str) -> str:
    """Canonical Auchan product page URL for an already-validated slug."""
    return f"{SITE_BASE}/product/{slug}/"


def looks_like_waf(text: str) -> bool:
    """True when body looks like a Qrator/WAF HTML wall rather than an Auchan JSON response."""
    head = (text or "").lstrip()[:4000].lower()
    if not head or head.startswith("{") or head.startswith("["):
        return False
    return any(marker in head for marker in _WAF_MARKERS)


# END_BLOCK_INPUT_VALIDATION
# START_BLOCK_NORMALIZERS


def _as_mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _clean_str(value: Any, *, max_len: int = 500) -> str:
    if not isinstance(value, str):
        return ""
    text = _WS_RE.sub(" ", value).strip()
    return text[:max_len]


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
        s = value.strip().replace(",", ".")
        try:
            num = float(s)
        except ValueError:
            return None
        return round(num, 4) if math.isfinite(num) and num >= 0 else None
    return None


def _coerce_pos_float(value: Any) -> float | None:
    num = _coerce_nonneg_float(value)
    return num if (num is not None and num > 0) else None


def _safe_image_url(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = value.strip()
    if not cleaned:
        return ""
    return page_link(cleaned, SITE_BASE, IMAGE_HOSTS) or ""


def parse_pack_measure(text: str) -> tuple[int | None, int | None]:
    """Extract unambiguous ``(weight_g, volume_ml)`` from a package display or title string."""
    return _pack_evidence(text) or (None, None)


def _pack_evidence(text: str) -> tuple[int | None, int | None] | None:
    """None permits a fallback; (None, None) means a stated but unreliable pack size."""
    cleaned = _clean_str(text, max_len=300)
    if not cleaned or _MULTIPACK_RE.search(cleaned):
        return None
    size = None
    for match in _PACK_MEASURE_RE.finditer(cleaned):
        if _UNCERTAIN_BEFORE.search(cleaned[: match.start()]) or _UNCERTAIN_AFTER.match(cleaned[match.end() :]):
            return None, None
        current = _pack_token(match)
        if size is not None and size != current:
            return None, None
        size = current
    return size


def _pack_token(match: re.Match[str]) -> tuple[int | None, int | None]:
    raw_num = match.group(1).replace(",", ".")
    unit = match.group(2).lower()
    try:
        amount = float(raw_num)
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


def _extract_measure_from_specs(specs: list[AuchanSpecOut]) -> tuple[int | None, int | None]:
    """Fallback packaged net weight extraction from card characteristics when unambiguous."""
    for spec in specs:
        low = spec.label.lower()
        if low in ("масса нетто, кг", "вес нетто, кг"):
            kg = _coerce_pos_float(spec.value)
            if kg is not None and kg <= 50.0:
                return round(kg * 1000), None
        if low in ("масса нетто, г", "вес нетто, г"):
            g = _coerce_pos_float(spec.value)
            if g is not None and g <= 50_000.0:
                return round(g), None
    return None, None


def _parse_stock(raw: Mapping[str, Any]) -> tuple[bool | None, float | None, int | None]:
    active = raw.get("active")
    sale_active = raw.get("saleActive")
    stock = raw.get("stock")
    qty: float | None = None
    not_available: bool | None = None
    stores_count: int | None = None
    if isinstance(stock, Mapping):
        qty = _coerce_nonneg_float(stock.get("qty"))
        if isinstance(stock.get("not_available"), bool):
            not_available = stock["not_available"]
        shops = stock.get("shops")
        if isinstance(shops, list):
            stores_count = sum(
                1 for sh in shops if isinstance(sh, Mapping) and (_coerce_nonneg_float(sh.get("qty")) or 0.0) > 0
            )
    if active is False or sale_active is False or not_available is True:
        return False, qty, stores_count
    if qty is not None and qty <= 0:
        return False, qty, stores_count
    if not_available is False and (qty is None or qty > 0):
        return True, qty, stores_count
    if active is True and qty is not None and qty > 0:
        return True, qty, stores_count
    return None, qty, stores_count


def _parse_badges(raw: Mapping[str, Any]) -> tuple[bool, bool, int | None, float | None, float | None]:
    """Extract (is_private_label, badge_is_pl_discount, prog_min_qty, prog_pct, cashback_pct)."""
    is_private_label = False
    badge_pl_discount = False
    prog_min_qty: int | None = None
    prog_pct: float | None = None
    cashback_pct: float | None = None

    cashback = raw.get("cashback")
    if isinstance(cashback, Mapping):
        pct = R.coerce_price(cashback.get("percent"))
        if pct is not None and pct <= 100.0:
            cashback_pct = pct

    badges = raw.get("badges")
    if isinstance(badges, list):
        for badge in badges:
            if not isinstance(badge, Mapping):
                continue
            raw_bcode = badge.get("code")
            bcode = raw_bcode.strip().lower() if isinstance(raw_bcode, str) else ""
            meta = _as_mapping(badge.get("meta"))
            if bcode == "private_label":
                is_private_label = True
            elif bcode == "discount" and meta.get("is_pl_discount") is True:
                badge_pl_discount = True
            elif bcode.startswith("progress_discount"):
                q = R.coerce_int(meta.get("quantity") if meta.get("quantity") is not None else badge.get("quantity"))
                v = R.coerce_price(meta.get("value") if meta.get("value") is not None else badge.get("value"))
                if (
                    q is not None
                    and q >= 2
                    and v is not None
                    and v < 100.0
                    and (prog_min_qty is None or q < prog_min_qty)
                ):
                    prog_min_qty = q
                    prog_pct = v
            elif bcode == "cashback" and cashback_pct is None:
                pct = R.coerce_price(meta.get("percent"))
                if pct is not None and pct <= 100.0:
                    cashback_pct = pct
    return is_private_label, badge_pl_discount, prog_min_qty, prog_pct, cashback_pct


def _parse_prices(
    raw: Mapping[str, Any],
    *,
    in_stock: bool | None,
    badge_pl_discount: bool,
    weight_g: int | None,
    volume_ml: int | None,
) -> dict[str, Any]:
    """Separate everyday, loyalty-card («Карта АШАН»), per-100g deli, and unit prices."""
    price_obj = _as_mapping(raw.get("price"))
    old_obj = _as_mapping(raw.get("oldPrice"))
    disc = _as_mapping(raw.get("discount"))

    per_val = price_obj.get("per")
    raw_per = per_val.strip().lower() if isinstance(per_val, str) else ""
    price_unit, unit = _PER_UNIT_MAP.get(raw_per, ("", ""))
    cur_val = price_obj.get("currency")
    currency = (cur_val.strip().upper() or "RUB") if isinstance(cur_val, str) else ("RUB" if cur_val is None else "")

    is_pl = (disc.get("is_pl_discount") is True) or badge_pl_discount
    raw_price = R.coerce_price(price_obj.get("value")) if currency == "RUB" else None
    old_cur_val = old_obj.get("currency")
    old_currency = (
        (old_cur_val.strip().upper() or "RUB")
        if isinstance(old_cur_val, str)
        else ("RUB" if old_cur_val is None else "")
    )
    old_per_val = old_obj.get("per")
    old_per = (
        (old_per_val.strip().lower() or raw_per)
        if isinstance(old_per_val, str)
        else (raw_per if old_per_val is None else "")
    )
    raw_old = (
        R.coerce_price(old_obj.get("value"))
        if (old_currency == "RUB" and (not raw_per or old_per == raw_per))
        else None
    )

    out: dict[str, Any] = {
        "price_rub": None,
        "card_price_rub": None,
        "price_per_100g_rub": None,
        "card_price_per_100g_rub": None,
        "old_price_rub": None,
        "discount_percent": None,
        "unit": unit,
        "price_unit": price_unit,
        "unit_price_rub": None,
        "unit_price_basis": "",
        "is_pl_discount": is_pl,
    }
    if in_stock is False:
        return out

    if price_unit == "per_100g":
        if is_pl:
            # Loyalty card discount on weighed per-100g deli item: oldPrice is regular, price is card.
            out["card_price_per_100g_rub"] = raw_price
            if raw_old is not None and (raw_price is None or raw_old >= raw_price):
                out["price_per_100g_rub"] = raw_old
        else:
            out["price_per_100g_rub"] = raw_price
        if out["price_per_100g_rub"] is not None:
            out["unit_price_rub"] = round(float(out["price_per_100g_rub"]) * 10.0, 2)
            out["unit_price_basis"] = "per_kg"
        return out

    if price_unit not in ("per_item", "per_kg"):
        return out

    if is_pl:
        out["card_price_rub"] = raw_price
        if raw_old is not None and (raw_price is None or raw_old >= raw_price):
            out["price_rub"] = raw_old
    else:
        out["price_rub"] = raw_price
        if raw_old is not None and raw_price is not None and raw_old > raw_price:
            out["old_price_rub"] = raw_old
            disc_size = R.coerce_price(disc.get("size"))
            if disc_size is not None and disc_size < 100.0:
                out["discount_percent"] = disc_size

    everyday = out["price_rub"]
    if everyday is not None:
        if price_unit == "per_kg":
            out["unit_price_rub"] = round(float(everyday), 2)
            out["unit_price_basis"] = "per_kg"
        elif volume_ml is not None and volume_ml > 0:
            out["unit_price_rub"] = round(float(everyday) * 1000.0 / volume_ml, 2)
            out["unit_price_basis"] = "per_l"
        elif weight_g is not None and weight_g > 0:
            out["unit_price_rub"] = round(float(everyday) * 1000.0 / weight_g, 2)
            out["unit_price_basis"] = "per_kg"
    return out


def _parse_rating(raw: Mapping[str, Any]) -> tuple[float | None, int | None]:
    rate = raw.get("rate")
    if not isinstance(rate, Mapping):
        return None, None
    count = R.coerce_int(rate.get("reviews_qnt"))
    if count is not None and count < 0:
        count = None
    rating = R.coerce_rating(rate.get("rating"))
    if rating is not None and rating <= 0 and (count is None or count == 0):
        rating = None
    return rating, count


def _parse_category(raw: Mapping[str, Any]) -> str:
    names = raw.get("categoryNames")
    if isinstance(names, list):
        parts = [_clean_str(x, max_len=120) for x in names if isinstance(x, str) and x.strip()]
        if parts:
            return " / ".join(parts)
    cats = raw.get("categoryCodes")
    if isinstance(cats, list):
        parts = [
            _clean_str(c.get("name"), max_len=120)
            for c in cats
            if isinstance(c, Mapping) and isinstance(c.get("name"), str) and c.get("name", "").strip()
        ]
        if parts:
            return " / ".join(parts)
    return ""


# END_BLOCK_NORMALIZERS
# START_BLOCK_PARSERS


def _parse_search_item(raw: Mapping[str, Any]) -> AuchanProductOut | None:
    code_raw = raw.get("code")
    code = (extract_slug(code_raw) or "") if isinstance(code_raw, str) else ""
    title = _clean_str(raw.get("name") or raw.get("title"), max_len=300)
    if not code and not title:
        return None

    in_stock, stock_qty, _stores = _parse_stock(raw)
    is_pl_brand, badge_pl, prog_qty, prog_pct, cashback_pct = _parse_badges(raw)
    if in_stock is False:
        prog_qty = None
        prog_pct = None
        cashback_pct = None
    pkg_display = _clean_str(raw.get("package_display"), max_len=80)

    price_obj = _as_mapping(raw.get("price"))
    per_val = price_obj.get("per")
    raw_per = per_val.strip().lower() if isinstance(per_val, str) else ""
    pack = None
    if raw_per not in ("weight_kg", "weight_100g"):
        pack = _pack_evidence(pkg_display)
        named = _pack_evidence(title)
        if pack is None:
            pack = named
        elif named == (None, None):
            pack = (None, None)  # An estimate in the title cannot confirm an exact package label.
        elif named is not None and any(
            a is not None and b is not None and a != b for a, b in zip(pack, named, strict=True)
        ):
            # Compare like units only: a mass in the name cannot disprove a volume on the label.
            pack = (None, None)
    weight_g, volume_ml = pack or (None, None)

    prices = _parse_prices(
        raw,
        in_stock=in_stock,
        badge_pl_discount=badge_pl,
        weight_g=weight_g,
        volume_ml=volume_ml,
    )
    rating, review_count = _parse_rating(raw)
    offer_id_int = R.coerce_int(raw.get("id"))
    prod_id_int = R.coerce_int(raw.get("productId"))
    # merchantId=3 in the captured request, stock.storeId=18 in its listings: not the same namespace.
    stock_store = _as_mapping(raw.get("stock")).get("storeId")

    return AuchanProductOut(
        quoted_store_id=stock_store if type(stock_store) is int and stock_store > 0 else None,
        offer_id=str(offer_id_int) if offer_id_int is not None and offer_id_int > 0 else "",
        product_id=str(prod_id_int) if prod_id_int is not None and prod_id_int > 0 else "",
        code=code,
        gima_id=_scalar_str(raw.get("gimaId"), max_len=40),
        title=title,
        brand=_clean_str(raw.get("brandName"), max_len=120),
        category=_parse_category(raw),
        price_rub=prices["price_rub"],
        card_price_rub=prices["card_price_rub"],
        price_per_100g_rub=prices["price_per_100g_rub"],
        card_price_per_100g_rub=prices["card_price_per_100g_rub"],
        old_price_rub=prices["old_price_rub"],
        discount_percent=prices["discount_percent"],
        cashback_percent=cashback_pct,
        progressive_discount_min_qty=prog_qty,
        progressive_discount_percent=prog_pct,
        unit=prices["unit"],
        price_unit=prices["price_unit"],
        basket_step=_coerce_pos_float(raw.get("basketStep")),
        package_display=pkg_display,
        ambiguous_pack=pack == (None, None),
        weight_g=weight_g,
        volume_ml=volume_ml,
        unit_price_rub=prices["unit_price_rub"],
        unit_price_basis=prices["unit_price_basis"],
        in_stock=in_stock,
        stock_qty=stock_qty,
        rating=rating,
        review_count=review_count,
        is_private_label=is_pl_brand,
        url=card_url(code) if code else "",
        image=_safe_image_url(raw.get("imageUrl")),
    )


def parse_search_payload(payload: Any) -> dict[str, Any]:
    """Parse ``POST /v1/search`` JSON into ``{"status", "total", "items"}``.

    ``status`` is ``"ok"``, ``"empty"``, or ``"drift"``.
    """
    if not isinstance(payload, Mapping):
        return {"status": "drift", "total": None, "items": []}
    if "items" not in payload or not isinstance(payload.get("items"), list):
        return {"status": "drift", "total": None, "items": []}

    raw_groups = payload["items"]
    meta = _as_mapping(payload.get("meta"))
    total = R.coerce_int(payload.get("products_counter"))
    if total is not None and total < 0:
        total = None

    if not raw_groups:
        if total == 0 or meta.get("digi_is_zero_query") is True:
            return {"status": "empty", "total": 0, "items": []}
        return {"status": "empty", "total": total if total is not None else 0, "items": []}

    raw_products: list[Mapping[str, Any]] = []
    for entry in raw_groups:
        if not isinstance(entry, Mapping):
            continue
        nested = entry.get("products")
        if isinstance(nested, list):
            for prod in nested:
                if isinstance(prod, Mapping):
                    raw_products.append(prod)
        elif "code" in entry or "name" in entry:
            raw_products.append(entry)

    if not raw_products:
        if total == 0 or meta.get("digi_is_zero_query") is True:
            return {"status": "empty", "total": 0, "items": []}
        return {"status": "drift", "total": total, "items": []}

    items: list[AuchanProductOut] = []
    for prod in raw_products:
        parsed = _parse_search_item(prod)
        if parsed is not None:
            items.append(parsed)
    if not items:
        return {"status": "drift", "total": total, "items": []}
    return {"status": "ok", "total": total if total is not None else len(items), "items": items}


def parse_card_payload(
    payload: Any,
    *,
    fallback_slug: str = "",
    expected_slug: str = "",
) -> dict[str, Any] | None:
    """Parse ``GET /v1/catalog/product-detail`` JSON into card field dict, or None on drift."""
    if not isinstance(payload, Mapping):
        return None
    title = _clean_str(payload.get("title") or payload.get("name"), max_len=300)
    code_raw = payload.get("code")
    payload_slug = extract_slug(code_raw) if isinstance(code_raw, str) else None
    if expected_slug:
        exp = expected_slug.strip().lower()
        if payload_slug is not None and payload_slug != exp:
            return None
        if isinstance(code_raw, str) and code_raw.strip() and payload_slug is None:
            return None
    code = payload_slug or fallback_slug or expected_slug.strip().lower()
    if not title or not code:
        return None

    specs: list[AuchanSpecOut] = []
    raw_chars = payload.get("characteristics")
    if isinstance(raw_chars, list):
        for entry in raw_chars:
            if len(specs) >= 40:
                break
            if not isinstance(entry, Mapping):
                continue
            label = _clean_str(entry.get("title"), max_len=120)
            val = _scalar_str(entry.get("value"), max_len=300)
            if label and val:
                specs.append(AuchanSpecOut(label=label, value=val))

    in_stock, stock_qty, stores_count = _parse_stock(payload)
    is_pl_brand, badge_pl, prog_qty, prog_pct, cashback_pct = _parse_badges(payload)
    if in_stock is False:
        prog_qty = None
        prog_pct = None
        cashback_pct = None

    price_obj = _as_mapping(payload.get("price"))
    per_val = price_obj.get("per")
    raw_per = per_val.strip().lower() if isinstance(per_val, str) else ""
    if raw_per in ("weight_kg", "weight_100g"):
        weight_g, volume_ml = None, None
    else:
        weight_g, volume_ml = parse_pack_measure(title)
        if weight_g is None and volume_ml is None:
            weight_g, volume_ml = _extract_measure_from_specs(specs)

    prices = _parse_prices(
        payload,
        in_stock=in_stock,
        badge_pl_discount=badge_pl,
        weight_g=weight_g,
        volume_ml=volume_ml,
    )
    rating, review_count = _parse_rating(payload)

    brand_obj = payload.get("brand")
    brand = _clean_str(brand_obj.get("name"), max_len=120) if isinstance(brand_obj, Mapping) else ""
    if not brand:
        brand = _clean_str(payload.get("brandName"), max_len=120)

    desc_obj = payload.get("description")
    description = (
        _clean_str(desc_obj.get("content"), max_len=1200)
        if isinstance(desc_obj, Mapping)
        else _clean_str(desc_obj, max_len=1200)
    )

    nutrition: AuchanNutritionOut | None = None
    energy = payload.get("energy_value")
    if isinstance(energy, Mapping):
        kcal = _coerce_nonneg_float(energy.get("calories"))
        prot = _coerce_nonneg_float(energy.get("proteins"))
        fats = _coerce_nonneg_float(energy.get("fats"))
        carbs = _coerce_nonneg_float(energy.get("carbohydrates"))
        if any(v is not None for v in (kcal, prot, fats, carbs)):
            nutrition = AuchanNutritionOut(
                calories_kcal=kcal,
                proteins_g=prot,
                fats_g=fats,
                carbohydrates_g=carbs,
            )

    offer_id_int = R.coerce_int(payload.get("id"))
    prod_id_int = R.coerce_int(payload.get("productId"))
    image_raw = payload.get("catalogImageUrl") or payload.get("imageUrl")
    node = _as_mapping(payload.get("stock")).get("storeId")

    return {
        "quoted_store_id": node if type(node) is int and 0 < node < 10**12 else None,
        "offer_id": str(offer_id_int) if offer_id_int is not None and offer_id_int > 0 else "",
        "product_id": str(prod_id_int) if prod_id_int is not None and prod_id_int > 0 else "",
        "code": code,
        "gima_id": _scalar_str(payload.get("gimaId"), max_len=40),
        "ean": _scalar_str(payload.get("mainEan"), max_len=32),
        "title": title,
        "brand": brand,
        "category": _parse_category(payload),
        "description": description,
        "price_rub": prices["price_rub"],
        "card_price_rub": prices["card_price_rub"],
        "price_per_100g_rub": prices["price_per_100g_rub"],
        "card_price_per_100g_rub": prices["card_price_per_100g_rub"],
        "old_price_rub": prices["old_price_rub"],
        "discount_percent": prices["discount_percent"],
        "cashback_percent": cashback_pct,
        "progressive_discount_min_qty": prog_qty,
        "progressive_discount_percent": prog_pct,
        "unit": prices["unit"],
        "price_unit": prices["price_unit"],
        "basket_step": _coerce_pos_float(payload.get("basketStep")),
        "weight_g": weight_g,
        "volume_ml": volume_ml,
        "unit_price_rub": prices["unit_price_rub"],
        "unit_price_basis": prices["unit_price_basis"],
        "in_stock": in_stock,
        "stock_qty": stock_qty,
        "available_stores_count": stores_count,
        "rating": rating,
        "review_count": review_count,
        "is_private_label": is_pl_brand,
        "nutrition": nutrition,
        "specs": specs,
        "url": card_url(code),
        "image": _safe_image_url(image_raw),
    }


# END_BLOCK_PARSERS
