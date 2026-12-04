"""Pure parsing and validation logic for DOM Лента / ex-OBI (new.domlenta.ru).

Zero network calls, zero I/O, zero async code. Upstream ``offers:search``
returns prices in integer kopecks (e.g. ``449900`` = ``4499.00 ₽``), with
``cost`` carrying the struck-through pre-discount price when above ``price``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Pure URL/ID validation, kopeck-to-ruble conversion, DIY unit mapping, and payload parsing for DOM Лента.
# SCOPE: Pure deterministic parsing only; no httpx, asyncio, FastMCP, or filesystem I/O.
# DEPENDS: mcp_core.kit (page_link); mcp_core.resilience; stdlib html, math, re, urllib.parse, collections.abc, typing.
# LINKS: M-DOMLENTA; M-KIT; M-RESILIENCE; R-DOMLENTA-CONNECTOR; R-NO-FABRICATION; R-INPUT-TRUST; R-NAV-HOSTS.invariant; R-OUTPUT-PAGE-URLS.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# SITE_BASE/PAGE_HOSTS/FETCH_HOSTS/IMAGE_HOSTS: Strict host allowlist constants for new.domlenta.ru.
# SEARCH_REQUIRED_FAMILIES: Key families checked by resilience.shape_drift_warning.
# strict_page_url_path: Validate scheme, host, port, dots, userinfo and control chars before extracting path.
# extract_product_id: Extract positive numeric product_id from bare id or strict domlenta.ru URL.
# kopecks_to_rub: Convert positive finite kopecks to rubles; return None on 0/negative/bool/overflow.
# normalize_unit: Map upstream ISO/ERP unit codes (ST, M2, MTK, CAR, etc.) to Russian DIY labels.
# parse_offer_row: Normalize one offer dict from offers:search into canonical fields.
# parse_search_payload: Parse offers:search envelope into items and pagination metadata.
# parse_card_payload: Parse single-offer response with strict requested_id identity verification.
# looks_like_challenge: Detect QRATOR / anti-bot HTML walls in non-JSON responses.
# END_MODULE_MAP

from __future__ import annotations

import html as html_lib
import math
import re
import urllib.parse
from collections.abc import Mapping
from typing import Any

from mcp_core import resilience as R
from mcp_core.kit import page_link

# START_BLOCK_CONSTANTS
SITE_BASE = "https://new.domlenta.ru"
PAGE_HOSTS: tuple[str, ...] = ("new.domlenta.ru", "domlenta.ru", "www.domlenta.ru")
FETCH_HOSTS: tuple[str, ...] = ("new.domlenta.ru",)
IMAGE_HOSTS: tuple[str, ...] = ("media.domlenta.ru", "new.domlenta.ru", "domlenta.ru")

SEARCH_REQUIRED_FAMILIES: tuple[tuple[str, ...], ...] = (
    ("data[].product_id",),
    ("data[].name",),
    ("data[].price",),
)

_BARE_ID_RE = re.compile(r"^[1-9]\d{0,11}$")
_PRODUCT_PATH_RE = re.compile(
    r"^/product/(?:[a-z0-9][a-z0-9_-]{0,220}-)?([1-9]\d{0,11})(?:/[1-9]\d{0,11})?/?$",
    re.IGNORECASE,
)
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,240}$", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")

_UNIT_MAP: dict[str, str] = {
    "ST": "шт.",
    "PC": "шт.",
    "PCE": "шт.",
    "NIU": "шт.",
    "EA": "шт.",
    "M2": "м²",
    "MTK": "м²",
    "SQM": "м²",
    "M": "м.п.",
    "LM": "м.п.",
    "MTR": "м.п.",
    "PK": "уп.",
    "PAC": "уп.",
    "PACK": "уп.",
    "CAR": "уп.",
    "BOX": "кор.",
    "ROL": "рул.",
    "L": "л",
    "LTR": "л",
    "KG": "кг",
    "KGM": "кг",
    "SET": "компл.",
}

_CHALLENGE_MARKERS: tuple[str, ...] = (
    "/__qrator/",
    "qrator",
    "qauth.js",
    "ddos-guard",
    "checking your browser",
    "cf-challenge",
    "smartcaptcha",
    "servicepipe",
    "/xpvnsulc/",
)
_MAX_KOPECKS = 10**14
_MAX_DESCRIPTION_CHARS = 2_000
# END_BLOCK_CONSTANTS


# START_BLOCK_INPUT_AND_LINKS
_INVISIBLE_CHARS = frozenset(
    "\u00ad\u200b\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2060\u2061\u2062\u2063\u2064\ufeff"
    + "".join(chr(c) for c in range(0xFE00, 0xFE10))
)


def _has_control_or_bad_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch in _INVISIBLE_CHARS for ch in value)


def strict_page_url_path(raw: str, allowed_hosts: tuple[str, ...]) -> str | None:
    """Validate URL authority strictly (scheme, host, default port, no userinfo/dots/controls) and return path."""
    if not isinstance(raw, str) or _has_control_or_bad_chars(raw):
        return None
    text = raw.strip()
    if not text or any(ch.isspace() for ch in text) or "\\" in text or ".." in text or "%2e" in text.lower():
        return None
    if text.startswith("/"):
        if text.startswith("//"):
            return None
        try:
            return urllib.parse.urlsplit(text).path
        except ValueError:
            return None
    candidate = text if "://" in text else (f"https://{text}" if "//" not in text else text)
    try:
        parts = urllib.parse.urlsplit(candidate)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"}:
        return None
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return None
    if ":" in parts.netloc and port is None:
        return None
    if (parts.scheme == "https" and port not in (None, 443)) or (parts.scheme == "http" and port not in (None, 80)):
        return None
    raw_host = parts.netloc.split(":", 1)[0]
    if not raw_host or raw_host.startswith(".") or raw_host.endswith(".") or ".." in raw_host:
        return None
    host = raw_host.lower()
    if host not in {h.lower() for h in allowed_hosts}:
        return None
    return parts.path


def extract_product_id(product_id_or_url: str) -> str | None:
    """Extract a validated positive numeric DOM Лента product_id from a bare id or allowed-host URL."""
    if not isinstance(product_id_or_url, str) or _has_control_or_bad_chars(product_id_or_url):
        return None
    stripped = product_id_or_url.strip()
    if not stripped:
        return None
    if _BARE_ID_RE.fullmatch(stripped):
        return stripped
    path = strict_page_url_path(stripped, PAGE_HOSTS)
    if not path:
        return None
    match = _PRODUCT_PATH_RE.fullmatch(path)
    return match.group(1) if match else None


def product_url(code: object, offer_id: object = None) -> str:
    """Build a canonical product URL confined to ``PAGE_HOSTS``."""
    slug = code.strip().strip("/") if isinstance(code, str) else ""
    if not slug or not _SLUG_RE.fullmatch(slug):
        return ""
    oid = str(offer_id).strip() if isinstance(offer_id, (int, str)) and not isinstance(offer_id, bool) else ""
    rel = f"/product/{slug}/{oid}/" if oid and _BARE_ID_RE.fullmatch(oid) else f"/product/{slug}/"
    return page_link(rel, SITE_BASE, PAGE_HOSTS)


def clean_html(value: object) -> str:
    """Strip HTML tags and collapse whitespace into clean plain text."""
    if not isinstance(value, str) or not value.strip():
        return ""
    text = _HTML_TAG_RE.sub(" ", value)
    text = html_lib.unescape(text)
    return _WS_RE.sub(" ", text).strip()


# END_BLOCK_INPUT_AND_LINKS


# START_BLOCK_PRICES_AND_UNITS
def kopecks_to_rub(raw: object) -> float | None:
    """Convert positive finite upstream kopecks to rubles; return None on missing/0/negative/bool/overflow."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        if raw <= 0 or raw > _MAX_KOPECKS:
            return None
        return round(raw / 100.0, 2)
    if isinstance(raw, float):
        if not math.isfinite(raw) or raw <= 0 or raw > _MAX_KOPECKS:
            return None
        return round(raw / 100.0, 2)
    if isinstance(raw, str):
        s = raw.strip()
        if not s or len(s) > 20 or not s.isdigit():
            return None
        val = int(s)
        return round(val / 100.0, 2) if 0 < val <= _MAX_KOPECKS else None
    return None


def normalize_unit(raw: object) -> str:
    """Normalize upstream DOM Лента UOM code into a readable Russian DIY selling unit."""
    if not isinstance(raw, str) or not raw.strip():
        return ""
    token = raw.strip()
    mapped = _UNIT_MAP.get(token.upper())
    return mapped if mapped is not None else token


def _resolve_stock(raw: Mapping[str, Any]) -> tuple[bool | None, int | None, int | None]:
    is_active = raw.get("is_active")
    qty = R.coerce_int(raw.get("qty"))
    if qty is not None and qty < 0:
        qty = None

    stores_in_stock: int | None = None
    store_offers = raw.get("store_offers")
    if isinstance(store_offers, list):
        stores_in_stock = sum(
            1
            for so in store_offers
            if isinstance(so, Mapping) and (so.get("has_stock") is True or (R.coerce_int(so.get("stock_qty")) or 0) > 0)
        )

    if is_active is False:
        return False, qty if qty is not None else 0, stores_in_stock
    if qty is not None:
        return qty > 0, qty, stores_in_stock
    if stores_in_stock is not None:
        return stores_in_stock > 0, qty, stores_in_stock
    return (True if is_active is True else None), qty, stores_in_stock


def resolve_prices(
    raw: Mapping[str, Any],
    *,
    in_stock: bool | None,
) -> tuple[float | None, float | None, int | None, float | None, str, float | None]:
    """Derive everyday price, old price, discount, secondary unit price, secondary unit, and club price.

    OOS listings clear all price and promo fields to None (R-NO-FABRICATION).
    """
    if in_stock is False:
        return None, None, None, None, "", None

    price_rub = kopecks_to_rub(raw.get("price"))
    cost_rub = kopecks_to_rub(raw.get("cost"))
    old_price_rub = cost_rub if (price_rub is not None and cost_rub is not None and cost_rub > price_rub) else None

    discount_percent: int | None = None
    if price_rub is not None and old_price_rub is not None and old_price_rub > price_rub:
        pct = round((1.0 - price_rub / old_price_rub) * 100)
        discount_percent = pct if pct > 0 else None

    secondary_price = kopecks_to_rub(raw.get("info_price"))
    secondary_unit = normalize_unit(raw.get("alternative_uom")) if secondary_price is not None else ""
    club_price = kopecks_to_rub(raw.get("club_price")) or kopecks_to_rub(raw.get("loyalty_price"))
    if price_rub is not None and club_price is not None and club_price >= price_rub:
        club_price = None
    return price_rub, old_price_rub, discount_percent, secondary_price, secondary_unit, club_price


# END_BLOCK_PRICES_AND_UNITS


# START_BLOCK_PAYLOAD_PARSERS
def _extract_image(raw: Mapping[str, Any]) -> str:
    candidates: list[object] = [raw.get("main_image")]
    images = raw.get("images")
    if isinstance(images, list):
        for img in images[:3]:
            if isinstance(img, Mapping):
                candidates.append(img.get("url"))
            elif isinstance(img, str):
                candidates.append(img)
    for cand in candidates:
        if isinstance(cand, str) and cand.strip():
            link = page_link(cand, "https://media.domlenta.ru", IMAGE_HOSTS)
            if link:
                return link
    return ""


def _extract_categories(raw: Mapping[str, Any]) -> list[str]:
    cats = raw.get("categories_path")
    if not isinstance(cats, list):
        return []
    out: list[str] = []
    for entry in cats:
        if isinstance(entry, Mapping):
            name = R.flatten_text(entry.get("name"))
            if name:
                out.append(name)
    return out


def _format_dimensions(raw: Mapping[str, Any]) -> str:
    dims = [R.coerce_int(raw.get(k)) for k in ("length", "width", "height")]
    if all(d is not None and d > 0 for d in dims):
        return f"{dims[0]}x{dims[1]}x{dims[2]} мм"
    return ""


def parse_offer_row(raw: Any) -> dict[str, Any]:
    """Normalize one DOM Лента offer dict from ``offers:search``."""
    if not isinstance(raw, Mapping):
        raise ValueError(f"expected offer object, got {type(raw).__name__}")

    pid_num = R.coerce_int(raw.get("product_id"))
    product_id = str(pid_num) if pid_num is not None and pid_num > 0 else ""
    oid_num = R.coerce_int(raw.get("id"))
    offer_id = str(oid_num) if oid_num is not None and oid_num > 0 else ""

    title = clean_html(R.flatten_text(raw.get("name")))
    brand_raw = raw.get("brand")
    brand = (
        clean_html(R.flatten_text(brand_raw.get("name")))
        if isinstance(brand_raw, Mapping)
        else clean_html(R.flatten_text(brand_raw))
    )
    vendor_code = R.flatten_text(raw.get("vendor_code")) or R.flatten_text(raw.get("external_id")) or ""
    barcode = R.flatten_text(raw.get("barcode")) or ""

    in_stock, stock_qty, stores_in_stock = _resolve_stock(raw)
    price_rub, old_price_rub, discount_percent, sec_price, sec_unit, club_price = resolve_prices(raw, in_stock=in_stock)
    price_unit = normalize_unit(raw.get("uom"))

    weight_raw = raw.get("weight_gross") or raw.get("weight")
    weight_kg: float | None = None
    if (
        isinstance(weight_raw, (int, float))
        and not isinstance(weight_raw, bool)
        and math.isfinite(weight_raw)
        and weight_raw > 0
    ):
        weight_kg = round(float(weight_raw), 3)

    return {
        "product_id": product_id,
        "offer_id": offer_id,
        "vendor_code": vendor_code,
        "barcode": barcode,
        "title": title,
        "brand": brand,
        "price_rub": price_rub,
        "price_unit": price_unit,
        "old_price_rub": old_price_rub,
        "discount_percent": discount_percent,
        "secondary_price_rub": sec_price,
        "secondary_price_unit": sec_unit,
        "club_price_rub": club_price,
        "in_stock": in_stock,
        "stock_qty": stock_qty,
        "stores_in_stock": stores_in_stock,
        "weight_kg": weight_kg,
        "dimensions_mm": _format_dimensions(raw),
        "category_path": _extract_categories(raw),
        "description": clean_html(R.flatten_text(raw.get("description")))[:_MAX_DESCRIPTION_CHARS],
        "url": product_url(raw.get("code"), offer_id),
        "image": _extract_image(raw),
    }


def parse_search_payload(payload: Any) -> dict[str, Any]:
    """Parse ``POST /api/v1/catalog/offers:search/`` JSON envelope."""
    if not isinstance(payload, Mapping):
        raise ValueError(f"search payload must be a JSON object, got {type(payload).__name__}")
    if payload.get("errors"):
        raise ValueError(f"upstream API returned errors: {str(payload.get('errors'))[:160]}")
    data = payload.get("data")
    if not isinstance(data, list):
        raise ValueError("search payload missing 'data' list")

    items = [parse_offer_row(row) for row in data]
    meta = payload.get("meta")
    pag = meta.get("pagination") if isinstance(meta, Mapping) else None
    total = R.coerce_int(pag.get("total")) if isinstance(pag, Mapping) else None
    if total is not None and total < 0:
        total = None
    return {"items": items, "total_available": total}


def parse_card_payload(payload: Any, *, requested_id: str) -> dict[str, Any]:
    """Parse single-product ``offers:search`` response and strictly verify returned product_id."""
    if not isinstance(payload, Mapping):
        raise ValueError(f"card payload must be a JSON object, got {type(payload).__name__}")
    if payload.get("errors"):
        raise ValueError(f"upstream API returned errors: {str(payload.get('errors'))[:160]}")
    data = payload.get("data")
    if not isinstance(data, list):
        raise ValueError("card payload missing 'data' list")
    if not data:
        return {"status": "not_found"}

    row = parse_offer_row(data[0])
    if row["product_id"] != requested_id:
        raise ValueError(f"returned product_id {row['product_id']!r} does not match requested {requested_id!r}")
    if not row["title"]:
        raise ValueError(f"card payload for {requested_id} missing product title")
    return {"status": "ok", **row}


def looks_like_challenge(body: str) -> bool:
    """Detect QRATOR or WAF HTML walls in non-JSON bodies."""
    low = (body or "")[:12_000].lower()
    return any(marker in low for marker in _CHALLENGE_MARKERS)


# END_BLOCK_PAYLOAD_PARSERS
