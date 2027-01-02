"""Pure validation, price-truth normalization and JSON parsing for Yandex Lavka.

Zero network, filesystem, clock, or browser I/O lives in this module. All prices
flow through ``mcp_core.resilience.coerce_price`` so missing/zero/ambiguous values
always normalize to ``None`` (never ``0``).

Live-verified price semantics (2026-12-04, lavka.yandex.ru):
  * Anonymous sessions receive conditional first-order discounts
    (``discountCategory: "discount_for_beginners"``, ``menu_discount_for_beginners``,
    ``"скидка на первый заказ"``) on ~65% of items where ``currentPrice`` is the
    -50% beginner promo and ``oldPrice`` is the regular everyday price. Conditional
    first-order and Yandex Plus / Ya.Pay prices stay strictly separate in
    ``first_order_price_rub`` / ``plus_price_rub`` and never overwrite ``price_rub``.
  * Out-of-stock items (``available=false`` or ``comingSoon=true``) clear all
    prices, old prices, discount percentages and unit prices to ``None``.
  * Display titles contain U+00AD soft hyphens (``Моло\\xadко``); ``longTitle``
    is preferred and all soft hyphens/NBSPs are normalized.
"""
# START_MODULE_CONTRACT
# PURPOSE: Pure URL/host/port validation, SmartCaptcha/CSRF detection, price-truth separation and JSON parsing for Lavka.
# SCOPE: Offline parsing and normalization only; zero network, async, env, clock or filesystem I/O.
# DEPENDS: mcp_core.challenge, mcp_core.resilience; models_output; stdlib json,math,re,typing,urllib.parse.
# LINKS: M-LAVKA; M-LAVKA-PARSER; M-CHALLENGE; M-RESILIENCE; R-LAVKA-CONNECTOR; R-NO-FABRICATION; R-NO-PERSONAL-DATA; R-NAV-HOSTS.invariant.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# ALLOWED_HOSTS: Strict storefront hosts accepted by lavka_card URL inputs.
# IMAGE_HOSTS: Strict image hosts allowed on returned thumbnail URLs.
# validate_lavka_url: Strictly check scheme, host, dots, userinfo, control chars and standard port.
# extract_product_identifier: Extract validated Lavka slug or hex product ID from bare input or lavka.yandex.ru URL.
# extract_csrf_tokens: Read anonymous authProxyCsrfToken and csrfToken from #__page_props__-data HTML.
# detect_smartcaptcha: Detect positive Yandex SmartCaptcha signals via header, URL or HTML body.
# clean_display_text: Remove soft hyphens and normalize whitespace on Lavka titles and text.
# parse_pack_weight: Parse Russian weight/volume/count strings into typed amount, unit and weighted flag.
# compute_unit_price: Compute normalized RUB per kg/l/piece strictly from everyday price_rub.
# extract_prices: Enforce strict everyday vs first-order/Plus/cashback and OOS price rules.
# parse_search_response: Resolve goods against the product table; distinguish broken links from zero results.
# parse_card_response: Map /api/v1/providers/v1/product JSON with strict ID/slug verification.
# END_MODULE_MAP

from __future__ import annotations

import json
import math
import re
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from mcp_core import resilience as R
from mcp_core.challenge import detect_challenge_html, detect_challenge_url

from lavka_connector.models_output import LavkaCardResponse, LavkaSearchItemOut

# START_BLOCK_HOSTS_AND_IDS
ALLOWED_HOSTS: tuple[str, ...] = ("lavka.yandex.ru",)
IMAGE_HOSTS: tuple[str, ...] = (
    "avatars.mds.yandex.net",
    "yastatic.net",
    "images.grocery.yandex.net",
    "lavka.yandex.ru",
)
SITE_BASE = "https://lavka.yandex.ru"
API_HOST = "lavka.yandex.ru"

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufe00-\ufe0f\ufeff]")
_BARE_HEX_ID_RE = re.compile(r"^[a-f0-9]{24,64}$", re.IGNORECASE)
_BARE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,180}$", re.IGNORECASE)
_GOOD_PATH_RE = re.compile(r"^/(?:213/)?good/([a-z0-9][a-z0-9_-]{1,180})/?$", re.IGNORECASE)
_PAGE_PROPS_OPEN_RE = re.compile(r'<script[^<>]+id=["\']__page_props__-data["\'][^<>]*>', re.I)
_SCRIPT_CLOSE_RE = re.compile(r"</script\s*>", re.I)

_FIRST_ORDER_MARKERS: tuple[str, ...] = (
    "discount_for_beginners",
    "menu_discount_for_beginners",
    "first_order",
    "скидка на первый заказ",
    "на первый заказ",
)
_PLUS_PAY_MARKERS: tuple[str, ...] = (
    "yandex_plus",
    "ecombo",
    "ya_pay",
    "yapay",
    "yabank",
    "с плюсом",
    "яндекс плюс",
    "яндекс пэй",
    "с я.пэй",
    "по подписке",
    "с подпиской",
)
_CASHBACK_MARKERS: tuple[str, ...] = ("cashback", "кэшбэк", "кешбэк", "балл")

_PACK_RE = re.compile(
    r"(?P<num>\d+(?:[.,]\d+)?)\s*(?P<unit>кг|г|гр|л|мл|шт\.?|уп\.?)\b",
    re.IGNORECASE,
)
_WEIGHTED_HINT_RE = re.compile(r"\b(?:вес|весов\w*|на\s+развес)\b", re.IGNORECASE)


def _scalar_str(value: Any) -> str:
    """Coerce scalar str/int IDs and slugs cleanly without leaking dict/list repr()."""
    if isinstance(value, bool):
        return ""
    if isinstance(value, (str, int)):
        return str(value).strip()
    return ""


def _is_clean_host(raw_netloc: str, scheme: str, allowed: tuple[str, ...]) -> str | None:
    """Validate authority: no userinfo, no control/backslash, no leading/trailing/double dots, standard port only."""
    if not raw_netloc or "@" in raw_netloc or "\\" in raw_netloc or _CONTROL_CHAR_RE.search(raw_netloc):
        return None
    # Split host and optional port carefully (reject IPv6/malformed authorities).
    if "[" in raw_netloc or "]" in raw_netloc:
        return None
    host_part, sep, port_part = raw_netloc.partition(":")
    if sep:
        if not port_part.isdigit():
            return None
        port = int(port_part)
        if scheme == "https" and port != 443:
            return None
        if scheme == "http" and port != 80:
            return None
    host = host_part.lower()
    if not host or host.startswith(".") or host.endswith(".") or ".." in host:
        return None
    if host not in allowed:
        return None
    return host


def validate_lavka_url(url: str, *, allowed_hosts: tuple[str, ...] = ALLOWED_HOSTS) -> urllib.parse.SplitResult | None:
    """Strictly validate a Lavka URL for scheme, exact host, dot hygiene, userinfo and standard port."""
    if not isinstance(url, str) or _CONTROL_CHAR_RE.search(url):
        return None
    cleaned = url.strip()
    lowered = cleaned.lower()
    if not cleaned or "\\" in cleaned or ".." in cleaned or any(t in lowered for t in ("%2e", "%00", "%2f", "%5c")):
        return None
    try:
        parts = urllib.parse.urlsplit(cleaned)
    except ValueError:
        return None
    if parts.scheme not in ("https", "http"):
        return None
    if parts.username is not None or parts.password is not None:
        return None
    if _is_clean_host(parts.netloc, parts.scheme, allowed_hosts) is None:
        return None
    return parts


def extract_product_identifier(raw: str) -> str | None:
    """Validate a bare Lavka slug/hex product ID or strict lavka.yandex.ru /good/<slug> URL."""
    if not isinstance(raw, str) or _CONTROL_CHAR_RE.search(raw):
        return None
    cleaned = raw.strip()
    lowered = cleaned.lower()
    if not cleaned or "\\" in cleaned or ".." in cleaned or any(t in lowered for t in ("%2e", "%00", "%2f", "%5c")):
        return None
    if "/" not in cleaned and ":" not in cleaned and "?" not in cleaned and "#" not in cleaned:
        if _BARE_HEX_ID_RE.fullmatch(cleaned) or _BARE_SLUG_RE.fullmatch(cleaned):
            return cleaned.lower()
        return None
    parts = validate_lavka_url(cleaned, allowed_hosts=ALLOWED_HOSTS)
    if parts is None:
        return None
    match = _GOOD_PATH_RE.fullmatch(parts.path)
    return match.group(1).lower() if match else None


def build_product_url(slug: str | None) -> str:
    """Build canonical lavka.yandex.ru product URL from a validated slug."""
    if not isinstance(slug, str):
        return ""
    cleaned = slug.strip().lower()
    if not _BARE_SLUG_RE.fullmatch(cleaned):
        return ""
    return f"{SITE_BASE}/good/{cleaned}"


def sanitize_image_url(raw: Any) -> str | None:
    """Format template image URLs and enforce strict allowed image hosts/ports."""
    if isinstance(raw, dict):
        raw = raw.get("url")
    if not isinstance(raw, str) or _CONTROL_CHAR_RE.search(raw) or not raw.strip():
        return None
    url = raw.strip().replace("{w}x{h}", "500x500")
    parts = validate_lavka_url(url, allowed_hosts=IMAGE_HOSTS)
    if parts is None or parts.scheme != "https":
        return None
    return url


# END_BLOCK_HOSTS_AND_IDS


# START_BLOCK_CAPTCHA_AND_CSRF
class GuestBootstrapUnavailable(ValueError):
    """Recognized page schema explicitly provided no anonymous guest credential."""


def extract_csrf_tokens(html: str) -> tuple[str, str]:
    """Read storefront tokens; raise GuestBootstrapUnavailable on a recognized empty guest field."""
    if not isinstance(html, str) or not html:
        return "", ""
    open_match = _PAGE_PROPS_OPEN_RE.search(html)
    if not open_match:
        return "", ""
    close_match = _SCRIPT_CLOSE_RE.search(html, open_match.end())
    if not close_match:
        return "", ""
    try:
        data = json.loads(html[open_match.end() : close_match.start()])
    except json.JSONDecodeError:
        return "", ""
    if not isinstance(data, dict):
        return "", ""
    ap = data.get("authProxyCsrfToken")
    bff = data.get("csrfToken")
    if not isinstance(ap, str) or not isinstance(bff, str):
        return "", ""
    ap, bff = ap.strip(), bff.strip()
    # Distinguish a known explicit empty field from schema drift or broken HTML.
    if not ap and bff:
        raise GuestBootstrapUnavailable
    return ap, bff


def detect_smartcaptcha(status: int, headers: Mapping[str, str] | None, body: str, url: str = "") -> str | None:
    """Return a diagnostic reason when Yandex SmartCaptcha is positively detected, else None."""
    if (url_match := detect_challenge_url(url)) and url_match.challenge_type == "smartcaptcha":
        return url_match.reason
    if headers:
        for key, value in headers.items():
            if key.lower() == "x-yandex-captcha" and str(value).strip():
                return f"x-yandex-captcha header ({str(value).strip()[:32]})"
    lowered_url = (url or "").lower()
    if "/showcaptcha" in lowered_url:
        return "SmartCaptcha redirect (/showcaptcha)"
    if isinstance(body, str) and body.strip():
        match = detect_challenge_html(body, url=url)
        if match is not None and (
            match.challenge_type == "smartcaptcha" or "вы не робот" in body.lower() or "smartcaptcha" in body.lower()
        ):
            return match.reason
        if status in (403, 200) and any(
            marker in body.lower() for marker in ("smartcaptcha", "/showcaptcha", "checkbox_captcha", "вы не робот")
        ):
            return "SmartCaptcha HTML wall"
    return None


# END_BLOCK_CAPTCHA_AND_CSRF


# START_BLOCK_WEIGHT_AND_PRICING
def clean_display_text(value: Any) -> str | None:
    """Strip soft hyphens (U+00AD) and normalize Unicode whitespace."""
    if not isinstance(value, str):
        return None
    cleaned = value.replace("\xad", "").replace("\u00a0", " ").replace("\u202f", " ").replace("\u2009", " ")
    cleaned = " ".join(cleaned.split()).strip()
    return cleaned or None


def parse_pack_weight(
    amount_text: Any,
    options: Mapping[str, Any] | None = None,
    *,
    title: str | None = None,
) -> tuple[str | None, float | None, str | None, bool]:
    """Parse pack weight/volume/count and weighted-produce flag."""
    weight_text = clean_display_text(amount_text)
    opts = options if isinstance(options, Mapping) else {}
    qtype = str(opts.get("quantityType") or "").strip().lower()
    is_weighted = qtype in ("weight", "weighted", "kg", "gram") or bool(title and _WEIGHTED_HINT_RE.search(title))

    if not weight_text:
        return None, None, None, is_weighted

    match = _PACK_RE.search(weight_text)
    if not match:
        return weight_text, None, None, is_weighted
    raw_num = match.group("num").replace(",", ".")
    try:
        amount = float(raw_num)
    except ValueError:
        return weight_text, None, None, is_weighted
    if not math.isfinite(amount) or amount <= 0:
        return weight_text, None, None, is_weighted

    raw_unit = match.group("unit").lower().rstrip(".")
    unit_map = {"г": "g", "гр": "g", "кг": "kg", "мл": "ml", "л": "l", "шт": "pcs", "уп": "pcs"}
    canonical = unit_map.get(raw_unit)
    return weight_text, amount, canonical, is_weighted


def compute_unit_price(
    price_rub: float | None,
    pack_amount: float | None,
    pack_unit: str | None,
) -> tuple[float | None, str | None]:
    """Compute normalized per-kg / per-l / per-piece price strictly from everyday price_rub."""
    if price_rub is None or pack_amount is None or pack_unit is None:
        return None, None
    if not (math.isfinite(price_rub) and price_rub > 0 and math.isfinite(pack_amount) and pack_amount > 0):
        return None, None
    if pack_unit == "g":
        return round(price_rub / (pack_amount / 1000.0), 2), "₽/кг"
    if pack_unit == "kg":
        return round(price_rub / pack_amount, 2), "₽/кг"
    if pack_unit == "ml":
        return round(price_rub / (pack_amount / 1000.0), 2), "₽/л"
    if pack_unit == "l":
        return round(price_rub / pack_amount, 2), "₽/л"
    if pack_unit == "pcs":
        return round(price_rub / pack_amount, 2), "₽/шт"
    return None, None


@dataclass(frozen=True)
class LavkaPriceBreakdown:
    price_rub: float | None
    old_price_rub: float | None
    discount_percent: int | None
    first_order_price_rub: float | None
    plus_price_rub: float | None
    plus_cashback_points: float | None
    is_available: bool | None
    conditional_only: bool


def _discount_marker_entries(product: Mapping[str, Any]) -> list[str]:
    """Collect normalized marker entries per badge/sticker/discount record so cashback badges stay isolated."""
    entries: list[str] = []
    dp = product.get("discountPricing")
    if isinstance(dp, Mapping):
        for key in ("discountCategory", "discountType", "label"):
            val = dp.get(key)
            if isinstance(val, str) and val.strip():
                entries.append(val.strip().lower())
        cats = dp.get("discountAnalyticsCategories")
        if isinstance(cats, list):
            for entry in cats:
                if isinstance(entry, Mapping):
                    parts = [
                        val.strip().lower()
                        for key in ("category", "discountType")
                        if isinstance(val := entry.get(key), str) and val.strip()
                    ]
                    if parts:
                        entries.append(" ".join(parts))
        promo_labels = dp.get("promoLabels")
        if isinstance(promo_labels, Mapping):
            items = promo_labels.get("items")
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, Mapping):
                        parts = [
                            val.strip().lower()
                            for key in ("shortLabel", "longLabel")
                            if isinstance(val := item.get(key), str) and val.strip()
                        ]
                        if parts:
                            entries.append(" ".join(parts))
    stickers = product.get("stickersV2")
    if isinstance(stickers, list):
        for st in stickers:
            if isinstance(st, Mapping):
                parts = [
                    val.strip().lower()
                    for key in ("stickerId", "text")
                    if isinstance(val := st.get(key), str) and val.strip()
                ]
                if parts:
                    entries.append(" ".join(parts))
    return entries


def _extract_cashback_points(product: Mapping[str, Any]) -> float | None:
    dp = product.get("discountPricing")
    if isinstance(dp, Mapping):
        cb = R.coerce_price(dp.get("cashback"))
        if cb is not None:
            return cb
    for key in ("cashback", "plusCashback", "cashbackAmount"):
        val = product.get(key)
        cb = R.coerce_price(val.get("amount") or val.get("value")) if isinstance(val, Mapping) else R.coerce_price(val)
        if cb is not None:
            return cb
    return None


def extract_prices(product: Mapping[str, Any]) -> LavkaPriceBreakdown:
    """Enforce Lavka grocery price truth: everyday vs first-order/Plus/cashback and OOS."""
    avail_raw = product.get("available")
    coming_soon = product.get("comingSoon") is True
    is_available: bool | None
    if coming_soon or avail_raw is False:
        is_available = False
    elif avail_raw is True:
        is_available = True
    else:
        is_available = None

    if is_available is False:
        return LavkaPriceBreakdown(
            price_rub=None,
            old_price_rub=None,
            discount_percent=None,
            first_order_price_rub=None,
            plus_price_rub=None,
            plus_cashback_points=None,
            is_available=False,
            conditional_only=False,
        )

    cur_price = R.coerce_price(product.get("currentPrice"))
    if cur_price is None:
        dp = product.get("discountPricing")
        if isinstance(dp, Mapping):
            cur_price = R.coerce_price(dp.get("price"))
    old_price = R.coerce_price(product.get("oldPrice"))
    cashback_pts = _extract_cashback_points(product)

    marker_entries = _discount_marker_entries(product)
    is_first_order = any(any(m in entry for m in _FIRST_ORDER_MARKERS) for entry in marker_entries)
    is_plus_pay = any(
        not any(cb in entry for cb in _CASHBACK_MARKERS) and any(m in entry for m in _PLUS_PAY_MARKERS)
        for entry in marker_entries
    )

    if is_first_order:
        # Anonymous Lavka puts the -50% beginner promo in currentPrice and the real
        # everyday price in oldPrice. Never promote beginner promo into price_rub,
        # and reject bogus oldPrice <= currentPrice.
        everyday = old_price if (old_price is not None and (cur_price is None or old_price > cur_price)) else None
        return LavkaPriceBreakdown(
            price_rub=everyday,
            old_price_rub=None,
            discount_percent=None,
            first_order_price_rub=cur_price,
            plus_price_rub=None,
            plus_cashback_points=cashback_pts,
            is_available=is_available,
            conditional_only=everyday is None and cur_price is not None,
        )

    if is_plus_pay:
        everyday = old_price if (old_price is not None and (cur_price is None or old_price > cur_price)) else None
        return LavkaPriceBreakdown(
            price_rub=everyday,
            old_price_rub=None,
            discount_percent=None,
            first_order_price_rub=None,
            plus_price_rub=cur_price,
            plus_cashback_points=cashback_pts,
            is_available=is_available,
            conditional_only=everyday is None and cur_price is not None,
        )

    # Regular everyday price (including unconditional supplier/markdown discounts).
    clean_old: float | None = None
    discount_pct: int | None = None
    if cur_price is not None and old_price is not None and old_price > cur_price:
        clean_old = old_price
        discount_pct = round(((old_price - cur_price) / old_price) * 100)
    return LavkaPriceBreakdown(
        price_rub=cur_price,
        old_price_rub=clean_old,
        discount_percent=discount_pct,
        first_order_price_rub=None,
        plus_price_rub=None,
        plus_cashback_points=cashback_pts,
        is_available=is_available,
        conditional_only=False,
    )


# END_BLOCK_WEIGHT_AND_PRICING


# START_BLOCK_RESPONSE_PARSERS
def _to_search_item(raw: Mapping[str, Any]) -> tuple[LavkaSearchItemOut, bool]:
    pid = _scalar_str(raw.get("id")) or None
    slug_raw = _scalar_str(raw.get("deepLink")).lower() or None
    slug = slug_raw if slug_raw and _BARE_SLUG_RE.fullmatch(slug_raw) else None
    title = clean_display_text(raw.get("longTitle")) or clean_display_text(raw.get("title"))
    prices = extract_prices(raw)
    opts = raw.get("options") if isinstance(raw.get("options"), Mapping) else None
    w_text, p_amt, p_unit, is_w = parse_pack_weight(raw.get("amount"), opts, title=title)
    u_price, u_unit = compute_unit_price(prices.price_rub, p_amt, p_unit)
    max_qty = R.coerce_int(raw.get("maxAmount"))
    if max_qty is None:
        max_qty = R.coerce_int(raw.get("quantityLimit"))
    if max_qty is not None and max_qty < 0:
        max_qty = None
    item = LavkaSearchItemOut(
        product_id=pid,
        slug=slug,
        title=title,
        price_rub=prices.price_rub,
        old_price_rub=prices.old_price_rub,
        discount_percent=prices.discount_percent,
        first_order_price_rub=prices.first_order_price_rub,
        plus_price_rub=prices.plus_price_rub,
        plus_cashback_points=prices.plus_cashback_points,
        weight_text=w_text,
        pack_amount=p_amt,
        pack_unit=p_unit,
        is_weighted=is_w,
        unit_price_rub=u_price,
        unit_price_unit=u_unit,
        is_available=prices.is_available,
        is_low_stock=raw.get("isLowStock") if isinstance(raw.get("isLowStock"), bool) else None,
        max_order_qty=max_qty,
        is_adult=raw.get("adult") if isinstance(raw.get("adult"), bool) else None,
        url=build_product_url(slug) or None,
        image_url=sanitize_image_url(raw.get("snippetImage")),
    )
    return item, prices.conditional_only


def parse_search_response(payload: Any, *, limit: int = 20) -> tuple[list[LavkaSearchItemOut], list[str], bool]:
    """Parse /api/v1/providers/search/v3/lavka JSON into typed grocery items and warnings."""
    if not isinstance(payload, Mapping):
        raise ValueError("Lavka search response is not a JSON object")
    layout = payload.get("layoutItems")
    cache_products = payload.get("cacheProducts")
    if not isinstance(layout, list) or not isinstance(cache_products, list):
        raise ValueError("Lavka search response missing layoutItems or cacheProducts arrays")

    by_id: dict[str, Mapping[str, Any]] = {}
    for entry in cache_products:
        if isinstance(entry, Mapping) and entry.get("type") == "good":
            entry_id = _scalar_str(entry.get("id"))
            if entry_id:
                by_id[entry_id] = entry

    parsed_rows: list[tuple[LavkaSearchItemOut, bool]] = []
    conditional_only_count = 0
    seen: set[str] = set()
    missing_goods = False
    for slot in layout:
        if not isinstance(slot, Mapping) or slot.get("type") != "good":
            continue
        gid = _scalar_str(slot.get("id"))
        if gid in seen:
            continue
        raw = by_id.get(gid)
        if raw is None:
            missing_goods = True
            continue
        seen.add(gid)
        item, cond_only = _to_search_item(raw)
        if cond_only:
            conditional_only_count += 1
        parsed_rows.append((item, cond_only))
        if len(parsed_rows) >= limit:
            break

    if not parsed_rows:
        if missing_goods:
            raise ValueError("Lavka layout goods did not match any cached product IDs")
        return [], [], True

    items = [it for it, _ in parsed_rows]
    warnings: list[str] = []
    if missing_goods:
        warnings.append("shape_drift: some Lavka goods could not be matched to a product ID")
    all_oos = all(it.is_available is False for it in items)
    all_cond_only = conditional_only_count == len(items)
    if all_oos:
        warnings.append("info:all_out_of_stock: every returned Lavka item is currently out of stock")
    elif all_cond_only:
        warnings.append(
            "info:conditional_price_only: Lavka returned only conditional first-order/Plus prices without everyday prices"
        )
    elif conditional_only_count > 0:
        warnings.append(
            f"info:conditional_price_only: {conditional_only_count}/{len(items)} items showed only conditional prices"
        )

    warnings.extend(R.validate_items([it.model_dump() for it in items], require_title=True, absent_price=None))
    everyday_candidates = [
        it.model_dump() for it, cond_only in parsed_rows if it.is_available is not False and not cond_only
    ]
    if everyday_candidates:
        for warn in R.validate_items(everyday_candidates, require_title=False, absent_price="no_prices_on_page"):
            if warn not in warnings:
                warnings.append(warn)
    return items, warnings, False


def _parse_numeric_measure(raw: Any) -> float | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        return val if math.isfinite(val) and val >= 0 else None
    if isinstance(raw, str):
        m = re.search(r"(\d+(?:[.,]\d+)?)", raw.replace("\u00a0", " "))
        if m:
            try:
                val = float(m.group(1).replace(",", "."))
                return val if math.isfinite(val) and val >= 0 else None
            except ValueError:
                return None
    return None


def _extract_nutrition(product: Mapping[str, Any]) -> tuple[float | None, float | None, float | None, float | None]:
    opts = product.get("options")
    ing = opts.get("ingredients") if isinstance(opts, Mapping) else None
    traits = ing.get("pfcTraits") if isinstance(ing, Mapping) else None
    cal = prot = fat = carb = None
    if isinstance(traits, list):
        for tr in traits:
            if not isinstance(tr, Mapping):
                continue
            tid = str(tr.get("id") or "").lower()
            raw_measures = tr.get("measures")
            measures: Mapping[str, Any] = raw_measures if isinstance(raw_measures, Mapping) else {}
            val = _parse_numeric_measure(measures.get("per100g"))
            if tid == "calories":
                cal = val
            elif tid == "protein":
                prot = val
            elif tid == "fat":
                fat = val
            elif tid in ("carbohydrate", "carbohydrates"):
                carb = val
    return cal, prot, fat, carb


def _extract_card_descriptions(product: Mapping[str, Any]) -> tuple[str | None, str | None, str | None]:
    ingredients: str | None = None
    shelf_life: str | None = None
    brand = clean_display_text(product.get("brand"))
    blocks = product.get("descriptionBlocks")
    if isinstance(blocks, list):
        for blk in blocks:
            if not isinstance(blk, Mapping):
                continue
            attrs = [str(a).lower() for a in (blk.get("attributes") or []) if isinstance(a, str)]
            title = (clean_display_text(blk.get("title")) or "").lower()
            val = clean_display_text(blk.get("value"))
            if not val:
                continue
            if "ingredientsloc" in attrs or "состав" in title:
                ingredients = ingredients or val
            elif "shelf_life_unit" in attrs or "срок годности" in title:
                shelf_life = shelf_life or val
            elif ("brandloc" in attrs or title == "бренд") and not brand:
                brand = val
    return brand, ingredients, shelf_life


def parse_card_response(
    payload: Any,
    *,
    requested_id: str,
    tier: str,
) -> tuple[LavkaCardResponse, list[str]]:
    """Parse /api/v1/providers/v1/product JSON and strictly verify ID/slug match."""
    if not isinstance(payload, Mapping):
        raise ValueError("Lavka product response is not a JSON object")
    raw = payload.get("product")
    if not isinstance(raw, Mapping):
        raise ValueError("Lavka product response missing 'product' object")
    if raw.get("type") not in (None, "good"):
        raise ValueError(f"Lavka returned non-product object of type {raw.get('type')!r}")

    returned_id = _scalar_str(raw.get("id")).lower()
    returned_slug = _scalar_str(raw.get("deepLink")).lower()
    want = requested_id.strip().lower()
    if want not in (returned_id, returned_slug):
        raise ValueError(
            f"Lavka card identity mismatch: requested {want!r}, got id={returned_id!r} slug={returned_slug!r}"
        )

    title = clean_display_text(raw.get("longTitle")) or clean_display_text(raw.get("title"))
    prices = extract_prices(raw)
    raw_opts = raw.get("options")
    opts: Mapping[str, Any] = raw_opts if isinstance(raw_opts, Mapping) else {}
    w_text, p_amt, p_unit, is_w = parse_pack_weight(raw.get("amount"), opts, title=title)
    u_price, u_unit = compute_unit_price(prices.price_rub, p_amt, p_unit)
    brand, ingredients, shelf_life = _extract_card_descriptions(raw)
    cal, prot, fat, carb = _extract_nutrition(raw)

    raw_attrs = opts.get("attributes")
    attrs: Mapping[str, Any] = raw_attrs if isinstance(raw_attrs, Mapping) else {}
    raw_allergens = attrs.get("mainAllergens")
    allergens = (
        [str(a).strip() for a in raw_allergens if isinstance(a, str) and a.strip()]
        if isinstance(raw_allergens, list)
        else []
    )

    max_qty = R.coerce_int(raw.get("maxAmount"))
    if max_qty is None:
        max_qty = R.coerce_int(raw.get("quantityLimit"))
    if max_qty is not None and max_qty < 0:
        max_qty = None

    images = raw.get("imageUrlTemplates")
    img_url = sanitize_image_url(images[0]) if isinstance(images, list) and images else None
    if img_url is None:
        img_url = sanitize_image_url(raw.get("snippetImage"))

    warnings: list[str] = []
    if prices.is_available is False:
        warnings.append("info:out_of_stock: product is currently out of stock in the selected Lavka depot")
    elif prices.conditional_only:
        warnings.append("info:conditional_price_only: product showed only a conditional first-order/Plus price")
    elif prices.price_rub is None:
        warnings.append("price_missing: Lavka card carried no readable everyday price")

    card = LavkaCardResponse(
        status="success",
        product_id=_scalar_str(raw.get("id")) or None,
        slug=returned_slug if _BARE_SLUG_RE.fullmatch(returned_slug) else None,
        title=title,
        brand=brand,
        description=clean_display_text(raw.get("description")),
        price_rub=prices.price_rub,
        old_price_rub=prices.old_price_rub,
        discount_percent=prices.discount_percent,
        first_order_price_rub=prices.first_order_price_rub,
        plus_price_rub=prices.plus_price_rub,
        plus_cashback_points=prices.plus_cashback_points,
        weight_text=w_text,
        pack_amount=p_amt,
        pack_unit=p_unit,
        is_weighted=is_w,
        unit_price_rub=u_price,
        unit_price_unit=u_unit,
        is_available=prices.is_available,
        is_low_stock=raw.get("isLowStock") if isinstance(raw.get("isLowStock"), bool) else None,
        max_order_qty=max_qty,
        is_adult=raw.get("adult") if isinstance(raw.get("adult"), bool) else None,
        ingredients=ingredients,
        allergens=allergens,
        calories_per_100g=cal,
        protein_per_100g=prot,
        fat_per_100g=fat,
        carbs_per_100g=carb,
        shelf_life=shelf_life,
        url=build_product_url(returned_slug),
        image_url=img_url,
        tier_used=tier,
    )
    for warn in R.validate_offer(card.model_dump(exclude={"meta"}), require_title=True):
        if warn not in warnings:
            warnings.append(warn)
    return card, warnings


# END_BLOCK_RESPONSE_PARSERS
