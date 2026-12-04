"""Pure parsing and validation logic for Baucenter (baucenter.ru) Next.js SSR payloads.

Zero network calls, zero I/O, zero async code. Baucenter embeds its full state in
``<script id="__NEXT_DATA__" type="application/json">`` with prices in integer kopecks
(e.g. ``129000`` = ``1290.00 ₽/м²`` and ``alternative: 272061`` = ``2720.61 ₽/упак.``).
"""
# START_MODULE_CONTRACT
# PURPOSE: Pure URL/article validation, __NEXT_DATA__ extraction, kopeck/dual-unit pricing and spec parsing for Baucenter.
# SCOPE: Pure deterministic parsing only; no httpx, asyncio, FastMCP, or filesystem I/O.
# DEPENDS: mcp_core.kit (page_link); mcp_core.resilience; stdlib html, json, math, re, urllib.parse, collections.abc, typing.
# LINKS: M-BAUCENTER; M-KIT; M-RESILIENCE; R-BAUCENTER-CONNECTOR; R-NO-FABRICATION; R-INPUT-TRUST; R-NAV-HOSTS.invariant; R-OUTPUT-PAGE-URLS.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# SITE_BASE/PAGE_HOSTS/FETCH_HOSTS/IMAGE_HOSTS: Strict host allowlist constants for baucenter.ru.
# SEARCH_REQUIRED_FAMILIES: Key families checked by resilience.shape_drift_warning.
# strict_page_url_path: Validate scheme, host, default port, dots, userinfo and control chars before path extraction.
# extract_article_and_path: Validate bare article code or canonical baucenter.ru /product/...-<article>/ URL.
# extract_next_data: Pull and decode the __NEXT_DATA__ JSON payload from SSR HTML.
# kopecks_to_rub: Convert positive finite kopecks to rubles; None on 0/negative/bool/overflow.
# parse_search_html: Parse __NEXT_DATA__ search-page into normalized dual-unit DIY listings.
# parse_card_html: Parse __NEXT_DATA__ product.currentProductData with strict article verification.
# merge_card_with_live_search_row: Merge live regional price/stock/rating from search row into SSR card specs.
# looks_like_challenge: Detect DDoS-Guard / WAF challenge walls.
# END_MODULE_MAP

from __future__ import annotations

import html as html_lib
import json
import math
import re
import urllib.parse
from collections.abc import Mapping
from typing import Any

from mcp_core import resilience as R
from mcp_core.kit import page_link

# START_BLOCK_CONSTANTS
SITE_BASE = "https://baucenter.ru"
PAGE_HOSTS: tuple[str, ...] = ("baucenter.ru", "www.baucenter.ru")
FETCH_HOSTS: tuple[str, ...] = ("baucenter.ru",)
IMAGE_HOSTS: tuple[str, ...] = ("baucenter.ru", "www.baucenter.ru")

SEARCH_REQUIRED_FAMILIES: tuple[tuple[str, ...], ...] = (
    ("list[].article",),
    ("list[].title",),
    ("list[].price.main.price",),
)

_BARE_ARTICLE_RE = re.compile(r"^[1-9]\d{4,11}$")
_PRODUCT_PATH_RE = re.compile(r"^/product/[a-z0-9][a-z0-9_-]{1,260}-([1-9]\d{4,11})/?$", re.IGNORECASE)
_NEXT_DATA_OPEN_RE = re.compile(r'<script\b[^>]{0,400}\bid=["\']__NEXT_DATA__["\'][^>]{0,400}>', re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")

_OOS_TYPES = frozenset({"not-available", "out_of_stock", "out-of-stock", "unavailable", "archived", "none"})
_CHALLENGE_MARKERS: tuple[str, ...] = (
    "ddos-guard",
    "check.ddos-guard.net",
    "checking your browser",
    "cf-challenge",
    "/__qrator/",
    "qrator",
    "smartcaptcha",
    "servicepipe",
    "/xpvnsulc/",
)
_MAX_KOPECKS = 10**14
_MAX_SPECS = 80
_MAX_DESCRIPTION_CHARS = 2_000
# END_BLOCK_CONSTANTS


# START_BLOCK_INPUT_AND_LINKS
_INVISIBLE_CHARS = frozenset(
    "\u00ad\u200b\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2060\u2061\u2062\u2063\u2064\ufeff"
    + "".join(chr(c) for c in range(0xFE00, 0xFE10))
)


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch in _INVISIBLE_CHARS for ch in value)


def strict_page_url_path(raw: str, allowed_hosts: tuple[str, ...]) -> str | None:
    """Validate URL host, scheme, default port, no userinfo/control chars/trailing/leading/double dots."""
    if not isinstance(raw, str) or _has_control_chars(raw):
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
    if raw_host.lower() not in {h.lower() for h in allowed_hosts}:
        return None
    return parts.path


def extract_article_and_path(article_or_url: str) -> tuple[str | None, str | None]:
    """Return ``(article, verified_relative_path)`` from bare numeric article or strict baucenter.ru URL."""
    if not isinstance(article_or_url, str) or _has_control_chars(article_or_url):
        return None, None
    stripped = article_or_url.strip()
    if not stripped:
        return None, None
    if _BARE_ARTICLE_RE.fullmatch(stripped):
        return stripped, None
    path = strict_page_url_path(stripped, PAGE_HOSTS)
    if not path:
        return None, None
    match = _PRODUCT_PATH_RE.fullmatch(path)
    if not match:
        return None, None
    norm_path = path if path.endswith("/") else f"{path}/"
    return match.group(1), norm_path


def clean_html(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    text = _HTML_TAG_RE.sub(" ", value)
    text = html_lib.unescape(text)
    return _WS_RE.sub(" ", text).strip()


# END_BLOCK_INPUT_AND_LINKS


# START_BLOCK_PRICES_AND_STOCK
def kopecks_to_rub(raw: object) -> float | None:
    """Convert positive finite Baucenter kopecks to rubles; return None on 0/negative/bool/overflow."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return round(raw / 100.0, 2) if 0 < raw <= _MAX_KOPECKS else None
    if isinstance(raw, float):
        return round(raw / 100.0, 2) if (math.isfinite(raw) and 0 < raw <= _MAX_KOPECKS) else None
    if isinstance(raw, str):
        s = raw.strip()
        if not s or len(s) > 20 or not s.isdigit():
            return None
        val = int(s)
        return round(val / 100.0, 2) if 0 < val <= _MAX_KOPECKS else None
    return None


def _parse_availability(raw: Mapping[str, Any]) -> tuple[bool | None, str, float | None]:
    avail_type = R.flatten_text(raw.get("availableType")) or ""
    avail_low = avail_type.strip().lower()

    qty: float | None = None
    avail_list = raw.get("availability")
    if isinstance(avail_list, list):
        for entry in avail_list:
            if isinstance(entry, Mapping):
                cnt = entry.get("availabilityCount")
                if isinstance(cnt, Mapping):
                    amt = cnt.get("amount")
                    if isinstance(amt, (int, float)) and not isinstance(amt, bool) and math.isfinite(amt) and amt >= 0:
                        qty = round(float(amt), 3)
                        break

    if avail_low in _OOS_TYPES:
        return False, avail_type, qty
    if qty is not None:
        return qty > 0, avail_type, qty
    if avail_low in {"online", "offline", "offline-wish", "store"}:
        return True, avail_type, qty
    return None, avail_type, qty


def _resolve_prices(
    raw_price: Any,
    *,
    in_stock: bool | None,
) -> tuple[float | None, str, float | None, int | None, float | None, str, float | None]:
    """Resolve primary price + unit, old price, discount, secondary unit price + unit, and club price."""
    if in_stock is False or not isinstance(raw_price, Mapping):
        return None, "", None, None, None, "", None

    raw_main = raw_price.get("main")
    main: Mapping[str, Any] = raw_main if isinstance(raw_main, Mapping) else {}
    raw_alt = raw_price.get("alternative")
    alt: Mapping[str, Any] | None = raw_alt if isinstance(raw_alt, Mapping) else None
    if alt is None:
        add = raw_price.get("additional")
        if isinstance(add, list) and add and isinstance(add[0], Mapping):
            alt = add[0]

    price_rub = kopecks_to_rub(main.get("price"))
    price_unit = R.flatten_text(main.get("unit")) or ""
    base_rub = kopecks_to_rub(main.get("basePrice"))
    old_price_rub = base_rub if (price_rub is not None and base_rub is not None and base_rub > price_rub) else None

    discount_percent: int | None = None
    if price_rub is not None and old_price_rub is not None and old_price_rub > price_rub:
        pct = round((1.0 - price_rub / old_price_rub) * 100)
        discount_percent = pct if pct > 0 else None

    sec_price: float | None = None
    sec_unit = ""
    if isinstance(alt, Mapping):
        sec_price = kopecks_to_rub(alt.get("price"))
        if sec_price is not None:
            sec_unit = R.flatten_text(alt.get("unit")) or ""

    club_price = kopecks_to_rub(raw_price.get("clubPrice")) or kopecks_to_rub(raw_price.get("proPrice"))
    if price_rub is not None and club_price is not None and club_price >= price_rub:
        club_price = None
    return price_rub, price_unit, old_price_rub, discount_percent, sec_price, sec_unit, club_price


# END_BLOCK_PRICES_AND_STOCK


# START_BLOCK_NEXT_DATA_PARSERS
def extract_next_data(html_text: str) -> dict[str, Any]:
    """Extract and parse ``<script id="__NEXT_DATA__">`` JSON object from Baucenter HTML in O(N)."""
    match = _NEXT_DATA_OPEN_RE.search(html_text)
    if not match:
        raise ValueError("Baucenter HTML missing __NEXT_DATA__ script tag")
    json_start = match.end()
    end = html_text.find("</script>", json_start)
    if end < 0:
        raise ValueError("Baucenter __NEXT_DATA__ script tag is unterminated")
    try:
        parsed = json.loads(html_text[json_start:end])
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid __NEXT_DATA__ JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("__NEXT_DATA__ payload is not a JSON object")
    return parsed


def _extract_image(raw: Mapping[str, Any]) -> str:
    images = raw.get("images")
    if isinstance(images, list):
        for img in images[:3]:
            if isinstance(img, Mapping):
                link = page_link(img.get("path"), SITE_BASE, IMAGE_HOSTS)
                if link:
                    return link
    return ""


def _parse_rating(raw_rating: object, review_count: int | None) -> float | None:
    if review_count == 0:
        return None
    val = R.coerce_rating(raw_rating)
    return val if (val is not None and val > 0) else None


def parse_search_item(raw: Any) -> dict[str, Any]:
    """Normalize one product dict from Baucenter ``search-page.list``."""
    if not isinstance(raw, Mapping):
        raise ValueError(f"expected product object, got {type(raw).__name__}")

    article_raw = R.flatten_text(raw.get("article")) or ""
    article = article_raw if _BARE_ARTICLE_RE.fullmatch(article_raw) else ""
    id_num = R.coerce_int(raw.get("id"))
    internal_id = str(id_num) if id_num is not None and id_num > 0 else ""

    title = clean_html(R.flatten_text(raw.get("title")))
    brand = clean_html(R.flatten_text(raw.get("brand")))
    category = clean_html(R.flatten_text(raw.get("categoryName")))

    in_stock, avail_type, stock_qty = _parse_availability(raw)
    price_rub, price_unit, old_price, discount_pct, sec_price, sec_unit, club_price = _resolve_prices(
        raw.get("price"), in_stock=in_stock
    )
    review_count = R.coerce_int(raw.get("allreviews"))
    if review_count is not None and review_count < 0:
        review_count = None
    rating = _parse_rating(raw.get("rating"), review_count)

    return {
        "product_id": article,
        "internal_id": internal_id,
        "title": title,
        "brand": brand,
        "category": category,
        "price_rub": price_rub,
        "price_unit": price_unit,
        "old_price_rub": old_price,
        "discount_percent": discount_pct,
        "secondary_price_rub": sec_price,
        "secondary_price_unit": sec_unit,
        "club_price_rub": club_price,
        "rating": rating,
        "review_count": review_count,
        "in_stock": in_stock,
        "available_type": avail_type,
        "stock_qty": stock_qty,
        "url": page_link(raw.get("url"), SITE_BASE, PAGE_HOSTS),
        "image": _extract_image(raw),
    }


def parse_search_html(html_text: str) -> dict[str, Any]:
    """Parse Baucenter search HTML ``__NEXT_DATA__`` into normalized items and pagination."""
    next_data = extract_next_data(html_text)
    initial_state = ((next_data.get("props") or {}).get("pageProps") or {}).get("initialState")
    if not isinstance(initial_state, Mapping):
        raise ValueError("Baucenter __NEXT_DATA__ missing initialState")
    sp = initial_state.get("search-page")
    if not isinstance(sp, Mapping):
        raise ValueError("Baucenter __NEXT_DATA__ missing search-page")
    raw_list = sp.get("list")
    if not isinstance(raw_list, list):
        raise ValueError("Baucenter search-page missing 'list' array")

    items = [parse_search_item(row) for row in raw_list]
    total = R.coerce_int(sp.get("count"))
    if total is not None and total < 0:
        total = None
    # Baucenter's Redux initialState keeps default count=1 with isLoadedBalance=False and sortingList=[] on empty search.
    unpopulated_default = (
        sp.get("nothingFound") is None
        and total == 1
        and sp.get("isLoadedBalance") is False
        and not sp.get("sortingList")
    )
    honest_empty = not items and (sp.get("nothingFound") is True or total == 0 or unpopulated_default)
    if honest_empty:
        total = 0
    return {"items": items, "total_available": total, "honest_empty": honest_empty, "search_page": sp}


def parse_card_html(html_text: str, *, requested_article: str) -> dict[str, Any]:
    """Parse Baucenter product card HTML ``__NEXT_DATA__`` with strict article identity check."""
    next_data = extract_next_data(html_text)
    initial_state = ((next_data.get("props") or {}).get("pageProps") or {}).get("initialState")
    if not isinstance(initial_state, Mapping):
        raise ValueError("Baucenter card __NEXT_DATA__ missing initialState")
    prod_slice = initial_state.get("product")
    cpd = prod_slice.get("currentProductData") if isinstance(prod_slice, Mapping) else None
    prod = cpd.get("product") if isinstance(cpd, Mapping) else None
    if not isinstance(prod, Mapping) or not prod:
        return {"status": "not_found"}

    returned_article = R.flatten_text(prod.get("article")) or ""
    if returned_article != requested_article:
        raise ValueError(f"returned article {returned_article!r} does not match requested {requested_article!r}")

    title = clean_html(R.flatten_text(prod.get("title")))
    if not title:
        raise ValueError(f"Baucenter card {requested_article} missing title")

    id_num = R.coerce_int(prod.get("id"))
    internal_id = str(id_num) if id_num is not None and id_num > 0 else ""

    in_stock, avail_type, stock_qty = _parse_availability(prod)
    price_rub, price_unit, old_price, discount_pct, sec_price, sec_unit, club_price = _resolve_prices(
        prod.get("price"), in_stock=in_stock
    )

    specs: list[dict[str, str]] = []
    raw_props = prod.get("properties")
    if isinstance(raw_props, list):
        for prop in raw_props[:_MAX_SPECS]:
            if isinstance(prop, Mapping):
                label = clean_html(R.flatten_text(prop.get("title")))
                val = clean_html(R.flatten_text(prop.get("value")))
                if label and val:
                    specs.append({"label": label, "value": val})

    breadcrumbs: list[str] = []
    raw_bc = cpd.get("breadcrumbs") if isinstance(cpd, Mapping) else None
    if isinstance(raw_bc, list):
        for bc in raw_bc:
            if isinstance(bc, Mapping):
                bc_title = clean_html(R.flatten_text(bc.get("title")))
                if bc_title:
                    breadcrumbs.append(bc_title)

    weight_kg: float | None = None
    dimensions_mm = ""
    params = prod.get("productParams")
    if isinstance(params, Mapping):
        w = params.get("weight")
        if isinstance(w, Mapping) and isinstance(w.get("value"), (int, float)) and not isinstance(w.get("value"), bool):
            wv = float(w["value"])
            if math.isfinite(wv) and wv > 0:
                weight_kg = round(wv, 3)
        dim = params.get("dimensions")
        if isinstance(dim, Mapping):
            dv = R.flatten_text(dim.get("value"))
            du = R.flatten_text(dim.get("unit")) or "мм"
            if dv:
                dimensions_mm = f"{dv} {du}"

    return {
        "status": "ok",
        "product_id": returned_article,
        "internal_id": internal_id,
        "title": title,
        "brand": clean_html(R.flatten_text(prod.get("brand"))),
        "price_rub": price_rub,
        "price_unit": price_unit,
        "old_price_rub": old_price,
        "discount_percent": discount_pct,
        "secondary_price_rub": sec_price,
        "secondary_price_unit": sec_unit,
        "club_price_rub": club_price,
        "rating": None,
        "review_count": None,
        "in_stock": in_stock,
        "available_type": avail_type,
        "stock_qty": stock_qty,
        "weight_kg": weight_kg,
        "dimensions_mm": dimensions_mm,
        "category_path": breadcrumbs,
        "description": clean_html(R.flatten_text(prod.get("description")))[:_MAX_DESCRIPTION_CHARS],
        "specs": specs,
        "url": page_link(prod.get("url"), SITE_BASE, PAGE_HOSTS),
        "image": _extract_image(prod),
    }


def merge_card_with_live_search_row(card: dict[str, Any], live_row: Mapping[str, Any] | None) -> dict[str, Any]:
    """Fill SSR card's unhydrated regional price/stock/rating from the exact-article search row."""
    if not live_row:
        return card
    merged = dict(card)
    if live_row.get("in_stock") is not None:
        merged["in_stock"] = live_row["in_stock"]
    if live_row.get("available_type"):
        merged["available_type"] = live_row["available_type"]
    if live_row.get("stock_qty") is not None:
        merged["stock_qty"] = live_row["stock_qty"]
    if merged["in_stock"] is False:
        merged["price_rub"] = None
        merged["old_price_rub"] = None
        merged["discount_percent"] = None
        merged["secondary_price_rub"] = None
        merged["secondary_price_unit"] = ""
        merged["club_price_rub"] = None
    else:
        if merged.get("price_rub") is None and live_row.get("price_rub") is not None:
            merged["price_rub"] = live_row["price_rub"]
            merged["old_price_rub"] = live_row.get("old_price_rub")
            merged["discount_percent"] = live_row.get("discount_percent")
        if not merged.get("price_unit") and live_row.get("price_unit"):
            merged["price_unit"] = live_row["price_unit"]
        if merged.get("secondary_price_rub") is None and live_row.get("secondary_price_rub") is not None:
            merged["secondary_price_rub"] = live_row["secondary_price_rub"]
            merged["secondary_price_unit"] = live_row.get("secondary_price_unit", "")
        if merged.get("club_price_rub") is None and live_row.get("club_price_rub") is not None:
            cand_club = live_row["club_price_rub"]
            cur_price = merged.get("price_rub")
            if cur_price is None or cand_club < cur_price:
                merged["club_price_rub"] = cand_club
    if merged.get("rating") is None and live_row.get("rating") is not None:
        merged["rating"] = live_row["rating"]
    if merged.get("review_count") is None and live_row.get("review_count") is not None:
        merged["review_count"] = live_row["review_count"]
    return merged


def looks_like_challenge(body: str) -> bool:
    """Detect DDoS-Guard or WAF challenge walls (only when __NEXT_DATA__ is absent)."""
    if _NEXT_DATA_OPEN_RE.search(body or ""):
        return False
    low = (body or "")[:12_000].lower()
    return any(marker in low for marker in _CHALLENGE_MARKERS)


# END_BLOCK_NEXT_DATA_PARSERS
