"""Pure URL/PLU validation, __NEXT_DATA__ extractor JS, and JSON parser for Pyaterochka (5ka.ru).

Zero network, browser, filesystem, or environment I/O lives in this module.
All numeric/price coercion is overflow-safe and enforces ``R-NO-FABRICATION``:
missing, zero, out-of-stock, or conditional-only prices become ``None`` (never ``0``).

Live observations captured 2026-12-04 (5ka.ru / 5d.5ka.ru via Chrome CDP):
  * Search pages (``https://5ka.ru/search/?text=...``) and product cards
    (``https://5ka.ru/product/--<plu>/``) render Next.js SSR ``#__NEXT_DATA__``
    embedding the exact ``5d.5ka.ru/api/catalog/v2`` JSON inside
    ``props.pageProps.props.searchStore`` and ``productStore``.
  * On search items, ``prices`` is a dict ``{regular, discount, cpd_promo_price,
    cpd_promo_price_from_sum_cart}``; ``cpd_promo_price`` and ``promo.rebate``
    (e.g. ``% от 3 шт``) are strictly conditional and stay in ``card_price_rub``.
  * On product cards, ``prices`` is a list of ``{value, placement_type,
    price_signature}`` objects where ``promotional_primary`` can carry a
    multi-buy ``price_signature="от 3 шт"`` (PLU 3485660: ``76.78``) while the
    everyday single-unit sale price sits in ``promotional_secondary``
    (``price_signature="за 1 шт"``: ``94.99``) and ``regular_secondary``
    (``119.99``).
  * Weighted deli items (e.g. PLU 4282139) carry ``uom="кг"`` and attribute
    ``Вес=1.0 кг`` while pricing per 100 g (``price_unit_label="100 г"``,
    ``property_clarification="Цена за 100 г"``); ``price_unit_label`` and
    ``property_clarification`` win over ``uom``.
  * Missing PLUs redirect to ``https://5ka.ru/404/`` (``__NEXT_DATA__.page == "/404"``).
  * ``orange_loyalty_points`` ("Апельсинки" cashback points) are never prices.
"""
# START_MODULE_CONTRACT
# PURPOSE: Pure PLU/URL validation, Next.js extractor JS, ServicePipe wall detection and v2 JSON parsing for 5ka.ru.
# SCOPE: Pure parsing and validation only; no browser, HTTP, cache, env or filesystem I/O.
# DEPENDS: mcp_core.kit, mcp_core.resilience; models_output; stdlib math,re,typing,urllib.parse.
# LINKS: M-PYATEROCHKA; M-PYATEROCHKA-PARSER; M-KIT; M-RESILIENCE; R-PYATEROCHKA-CONNECTOR; R-NO-FABRICATION; R-INPUT-TRUST.
# KEYWORDS: Х5 Клуб, conditional price, pack minimum, cart threshold, coupon suffix.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# extract_product_id: Validate positive 2..12-digit PLU or PAGE_HOSTS 5ka.ru product URL.
# build_search_url: Build canonical https://5ka.ru/search/?text=... URL.
# build_card_url: Rebuild safe canonical https://5ka.ru/product/--<plu>/ navigation URL from validated digits.
# NEXT_DATA_EXTRACT_JS: Browser JS reading #__NEXT_DATA__ stores and positive ServicePipe wall markers.
# is_servicepipe_wall: Detect positive ServicePipe /xpvnsulc/, ?oirutpspca= or JS-loader challenge walls.
# is_card_not_found: Detect explicit 5ka /404 or isNotFound card responses.
# parse_unit_and_measure: Resolve honest unit ('шт'/'кг'/'100 г'), is_weighted, weight_g, volume_ml and package_text.
# _extract_condition_label: Keep card labels, price signature, rebate minimum and basket restrictions together.
# resolve_search_prices: Separate regular, old and conditional prices from search prices dict; clear on OOS.
# resolve_card_prices: Separate single-unit, old and conditional prices from card prices list; clear on OOS.
# parse_search_products: Parse searchStore/v2 search JSON into PyaterochkaSearchItemOut records.
# parse_card_product: Parse productStore/v2 card JSON into PyaterochkaCardResponse plus warnings.
# END_MODULE_MAP

from __future__ import annotations

import math
import re
import urllib.parse
from collections.abc import Mapping
from typing import Any

from mcp_core import resilience as R
from mcp_core.kit import on_bot_check_page, page_link, url_on_hosts

from pyaterochka_connector.models_output import PyaterochkaCardResponse, PyaterochkaSearchItemOut

# START_BLOCK_HOSTS_AND_URLS
ALLOWED_HOSTS: tuple[str, ...] = ("5ka.ru", "www.5ka.ru", "5d.5ka.ru")
PAGE_HOSTS: tuple[str, ...] = ("5ka.ru", "www.5ka.ru")
IMAGE_HOSTS: tuple[str, ...] = ("catalog-images.x5static.net", "5ka.ru", "www.5ka.ru")
SITE_BASE = "https://5ka.ru"
SEARCH_URL = f"{SITE_BASE}/search/"
HOME_URL = f"{SITE_BASE}/"

_PLU_DIGITS = r"[1-9]\d{1,11}"
_SAFE_SLUG = r"(?:[A-Za-z0-9_-]{1,200})?"
_BARE_PLU_RE = re.compile(rf"^{_PLU_DIGITS}$")
_PAGE_PRODUCT_RE = re.compile(rf"^/product/{_SAFE_SLUG}--({_PLU_DIGITS})/?$", re.I)
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")

_CONDITIONAL_SIG_RE = re.compile(
    r"(?:от\s+\d+|карт|клуб|х5|x5|корзин|подпис|пакет|при\s+покупк|бонус|купон|промокод)",
    re.I,
)
_SINGLE_UNIT_SIG_RE = re.compile(r"за\s*1\s*шт\b", re.I)
_PER_100G_RE = re.compile(r"(?:цена\s+за\s+)?100\s*г\b", re.I)
_PER_KG_RE = re.compile(r"(?:цена\s+за\s+(?:1\s*)?|^\s*(?:1\s*)?)кг\b", re.I)
_MULTIPACK_G_RE = re.compile(r"\b(\d{1,3})\s*[xх×]\s*(\d{1,4})\s*г\b", re.I)
_VOL_L_RE = re.compile(r"\b(\d{1,3}(?:[.,]\d{1,3})?)\s*л\b", re.I)
_VOL_ML_RE = re.compile(r"\b(\d{1,5}(?:[.,]\d{1,2})?)\s*мл\b", re.I)
_WT_KG_RE = re.compile(r"\b(\d{1,3}(?:[.,]\d{1,3})?)\s*кг\b", re.I)
_WT_G_RE = re.compile(r"\b(\d{1,5}(?:[.,]\d{1,2})?)\s*г\b", re.I)
_SERVICEPIPE_QUERY_RE = re.compile(r"[?&]oirutpsp(?:ca|sc|id)=", re.I)


# START_CONTRACT: extract_product_id
# PURPOSE: Validate a bare positive PLU code or PAGE_HOSTS-checked 5ka.ru product URL.
# INPUTS: Caller-supplied raw string (digits or URL/path).
# OUTPUTS: Validated positive digit string (2..12 digits, no leading zero), or None on malformed/off-host/fetch-only/bad-port input.
# SIDE_EFFECTS: None.
# END_CONTRACT: extract_product_id
def extract_product_id(raw: str) -> str | None:
    """Pull a validated positive numeric PLU from a bare code or PAGE_HOSTS 5ka URL."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or len(text) > 500 or _CTRL_RE.search(text):
        return None
    if ".." in text or "%2e" in text.lower() or "\\" in text or "@" in text:
        return None
    if _BARE_PLU_RE.fullmatch(text):
        return text
    try:
        parts = urllib.parse.urlsplit(text)
    except ValueError:
        return None
    if text.startswith("/") and not text.startswith("//"):
        path = parts.path
    elif url_on_hosts(text, PAGE_HOSTS, allow_schemeless=True):
        parsed = parts if parts.scheme else urllib.parse.urlsplit("https://" + text)
        if parsed.username or parsed.password:
            return None
        host = (parsed.hostname or "").lower()
        if not host or host.startswith(".") or host.endswith(".") or ".." in host:
            return None
        try:
            port = parsed.port
        except ValueError:
            return None
        scheme = parsed.scheme.lower()
        if port is not None and not ((scheme == "https" and port == 443) or (scheme == "http" and port == 80)):
            return None
        path = parsed.path
    else:
        return None

    match = _PAGE_PRODUCT_RE.fullmatch(path)
    return match.group(1) if match else None


def build_search_url(query: str) -> str:
    """Build canonical UTF-8 search URL on ``5ka.ru``."""
    return f"{SEARCH_URL}?text={urllib.parse.quote(query.strip(), safe='')}"


def build_card_url(product_id: str) -> str:
    """Rebuild canonical product navigation URL from validated PLU digits only."""
    return f"{SITE_BASE}/product/--{product_id}/"


# END_BLOCK_HOSTS_AND_URLS


# START_BLOCK_JS_EXTRACTOR
NEXT_DATA_EXTRACT_JS = """() => {
    const pathname = (location && location.pathname) || '';
    const search = (location && location.search) || '';
    const h1 = document.querySelector('h1');
    const h1Text = (h1 && h1.textContent ? h1.textContent : '').replace(/\\s+/g, ' ').trim();
    const servicepipeWall = pathname.startsWith('/xpvnsulc/')
        || /[?&]oirutpsp(?:ca|sc|id)=/i.test(search)
        || /разверните картинку правильно/i.test(h1Text)
        || !!document.querySelector(
            'script[src*="servicepipe.tech"], script[src*="sp_rotated_captcha"], '
            + '#id_spinner, js-challenge-loader, #id_captcha_frame_div, #captcha-holder, #captcha_root'
        );

    const ndEl = document.getElementById('__NEXT_DATA__');
    let page = '';
    let isNotFound = false;
    let searchResult = null;
    let product = null;
    let parseError = false;
    if (ndEl && ndEl.textContent) {
        try {
            const nd = JSON.parse(ndEl.textContent);
            page = typeof nd.page === 'string' ? nd.page : '';
            const props = (nd && nd.props && nd.props.pageProps && nd.props.pageProps.props) || {};
            isNotFound = props.isNotFound === true || page === '/404';
            if (typeof props.searchStore === 'string') {
                const ss = JSON.parse(props.searchStore);
                if (ss && typeof ss === 'object' && ss.result && typeof ss.result === 'object') {
                    searchResult = ss.result;
                }
            } else if (props.searchStore && typeof props.searchStore === 'object' && props.searchStore.result) {
                searchResult = props.searchStore.result;
            }
            if (typeof props.productStore === 'string') {
                const ps = JSON.parse(props.productStore);
                if (ps && typeof ps === 'object' && ps.product && typeof ps.product === 'object') {
                    product = ps.product;
                }
            } else if (props.productStore && typeof props.productStore === 'object' && props.productStore.product) {
                product = props.productStore.product;
            }
        } catch (e) {
            parseError = true;
        }
    }

    return JSON.stringify({
        page_url: (location && location.href) || '',
        page_title: document.title || '',
        next_page: page,
        is_not_found: isNotFound,
        servicepipe_wall: servicepipeWall,
        parse_error: parseError,
        search_result: searchResult,
        product: product,
    });
}"""
# END_BLOCK_JS_EXTRACTOR


# START_BLOCK_SAFE_COERCERS
def _clean_text(raw: Any, *, max_len: int = 500) -> str | None:
    """Safely extract clean display text without container ``repr()`` leaks."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return None
    text = R.flatten_text(raw)
    if not text:
        return None
    cleaned = " ".join(text.replace("\u00a0", " ").replace("\u202f", " ").split())
    if not cleaned:
        return None
    return cleaned[:max_len]


def _safe_price(raw: Any) -> float | None:
    """Overflow-safe positive ruble price coercion (None on 0/negative/bool/NaN/Inf/huge)."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        if raw <= 0 or raw > 10**11:
            return None
        return float(raw)
    if isinstance(raw, float):
        if not math.isfinite(raw) or raw <= 0 or raw > 1e11:
            return None
        return round(raw, 2)
    if isinstance(raw, str):
        if len(raw) > 64:
            return None
        val = R.coerce_price(raw)
        if val is None or not math.isfinite(val) or val <= 0 or val > 1e11:
            return None
        return round(val, 2)
    return None


def _safe_count(raw: Any) -> int | None:
    """Overflow-safe non-negative integer count coercion."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if 0 <= raw <= 10**11 else None
    if isinstance(raw, float):
        if not math.isfinite(raw) or raw < 0 or raw > 1e11:
            return None
        return int(raw)
    if isinstance(raw, str):
        if len(raw) > 32:
            return None
        val = R.coerce_int(raw)
        return val if val is not None and 0 <= val <= 10**11 else None
    return None


def _safe_rating(raw: Any) -> float | None:
    """Strict 0..5 star rating coercion rejecting booleans, negatives and over-long strings."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        fval = float(raw)
        if not math.isfinite(fval) or fval <= 0 or fval > 5.0:
            return None
        return round(fval, 2)
    if isinstance(raw, str):
        text = raw.strip()
        if not text or len(text) > 32 or text.startswith(("-", "−")):
            return None
        val = R.coerce_rating(text)
        if val is None or not math.isfinite(val) or val <= 0 or val > 5.0:
            return None
        return round(val, 2)
    return None


def _safe_plu(raw: Any) -> str | None:
    """Validate an upstream numeric PLU (positive 2..12 digits)."""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        if raw < 10 or raw >= 10**12:
            return None
        return str(raw)
    if isinstance(raw, str):
        text = raw.strip()
        return text if _BARE_PLU_RE.fullmatch(text) else None
    return None


def _parse_float_str(text: str) -> float | None:
    try:
        val = float(text.replace(",", "."))
    except ValueError:
        return None
    return val if math.isfinite(val) and 0 < val <= 1e7 else None


def _normalize_image_url(item: dict[str, Any]) -> str | None:
    links = item.get("image_links")
    if not isinstance(links, dict):
        media = item.get("media")
        links = media.get("image_links") if isinstance(media, dict) else None
    if not isinstance(links, dict):
        return None
    for bucket in ("small", "normal"):
        arr = links.get(bucket)
        if isinstance(arr, list):
            for cand in arr:
                if isinstance(cand, str) and cand.strip():
                    checked = page_link(cand, SITE_BASE, IMAGE_HOSTS)
                    if checked:
                        return checked
    return None


# END_BLOCK_SAFE_COERCERS


# START_BLOCK_WALL_AND_NOT_FOUND
def is_servicepipe_wall(payload: dict[str, Any]) -> bool:
    """Require positive ServicePipe wall evidence (/xpvnsulc/, ?oirutpspca=, or JS loader)."""
    if not isinstance(payload, dict):
        return False
    if payload.get("servicepipe_wall") is True:
        return True
    page_url = payload.get("page_url")
    if on_bot_check_page(page_url):
        return True
    if isinstance(page_url, str) and _SERVICEPIPE_QUERY_RE.search(page_url):
        return True
    raw_title = payload.get("page_title")
    title = raw_title.lower() if isinstance(raw_title, str) else ""
    return "доступ ограничен" in title or "servicepipe" in title


def is_card_not_found(payload: dict[str, Any]) -> bool:
    """Detect explicit 5ka.ru /404 redirect or Next.js isNotFound flag."""
    if not isinstance(payload, dict):
        return False
    if payload.get("is_not_found") is True:
        return True
    if payload.get("next_page") == "/404":
        return True
    page_url = payload.get("page_url")
    if isinstance(page_url, str):
        try:
            if urllib.parse.urlsplit(page_url).path.rstrip("/") == "/404":
                return True
        except ValueError:
            pass
    return False


# END_BLOCK_WALL_AND_NOT_FOUND


# START_BLOCK_UNIT_AND_PRICES
def _parse_measure_from_text(text: str) -> tuple[int | None, int | None]:
    """Extract explicit (weight_g, volume_ml) from a short package label."""
    if not text or len(text) > 160:
        return None, None
    norm = text.replace("\u00a0", " ").replace("\u202f", " ")
    weight_g: int | None = None
    volume_ml: int | None = None

    if mp := _MULTIPACK_G_RE.search(norm):
        cnt, per_g = int(mp.group(1)), int(mp.group(2))
        if 1 <= cnt <= 200 and 1 <= per_g <= 5000:
            weight_g = cnt * per_g
    if volume_ml is None:
        if m := _VOL_ML_RE.search(norm):
            v = _parse_float_str(m.group(1))
            if v is not None:
                volume_ml = round(v)
        elif m := _VOL_L_RE.search(norm):
            v = _parse_float_str(m.group(1))
            if v is not None:
                volume_ml = round(v * 1000)
    if weight_g is None:
        if m := _WT_G_RE.search(norm):
            v = _parse_float_str(m.group(1))
            if v is not None:
                weight_g = round(v)
        elif m := _WT_KG_RE.search(norm):
            v = _parse_float_str(m.group(1))
            if v is not None:
                weight_g = round(v * 1000)
    return weight_g, volume_ml


def parse_unit_and_measure(
    product: dict[str, Any],
) -> tuple[str | None, bool, int | None, int | None, str | None]:
    """Resolve ``(unit, is_weighted, weight_g, volume_ml, package_text)`` honestly."""
    price_unit = _clean_text(product.get("price_unit_label"), max_len=60)
    prop_clar = _clean_text(product.get("property_clarification"), max_len=80)
    pkg_qty = _clean_text(product.get("package_quantity"), max_len=80)
    uom = _clean_text(product.get("uom"), max_len=30)

    unit: str | None = None
    is_weighted = False
    if (price_unit and _PER_100G_RE.search(price_unit)) or (prop_clar and _PER_100G_RE.search(prop_clar)):
        unit = "100 г"
        is_weighted = True
    elif (
        (price_unit and _PER_KG_RE.search(price_unit))
        or (prop_clar and _PER_KG_RE.search(prop_clar))
        or (uom and uom.lower() == "кг" and not pkg_qty)
    ):
        unit = "кг"
        is_weighted = True
    else:
        unit = price_unit or uom or None
        is_weighted = bool(unit and unit.lower() in {"кг", "100 г", "г"})

    package_text = pkg_qty or prop_clar or (f"Цена за {unit}" if is_weighted and unit else None)

    weight_g: int | None = None
    volume_ml: int | None = None
    if not is_weighted:
        for candidate in (pkg_qty, prop_clar):
            if not candidate:
                continue
            w, v = _parse_measure_from_text(candidate)
            weight_g = weight_g if weight_g is not None else w
            volume_ml = volume_ml if volume_ml is not None else v
        attrs = product.get("attributes")
        if isinstance(attrs, list):
            for attr in attrs:
                if not isinstance(attr, dict):
                    continue
                aname = (_clean_text(attr.get("name"), max_len=60) or "").lower()
                aval = _clean_text(attr.get("value"), max_len=60)
                auom = _clean_text(attr.get("uom"), max_len=20)
                if not aval:
                    continue
                combined = f"{aval} {auom}" if auom else aval
                if aname == "вес" and weight_g is None:
                    w, _ = _parse_measure_from_text(combined)
                    weight_g = w
                elif aname in {"объем", "объём"} and volume_ml is None:
                    _, v = _parse_measure_from_text(combined)
                    volume_ml = v
        if weight_g is None and volume_ml is None:
            title_txt = _clean_text(product.get("name"), max_len=200) or ""
            w, v = _parse_measure_from_text(title_txt)
            weight_g = w
            volume_ml = v
    return unit, is_weighted, weight_g, volume_ml, package_text


def _rebate_condition(product: dict[str, Any]) -> str | None:
    promo = product.get("promo")
    if not isinstance(promo, dict):
        return None
    rebate = promo.get("rebate")
    if rebate is None:
        return None
    if not isinstance(rebate, dict):
        return "минимальное количество не уточнено"
    raw = rebate.get("units_to_activate")
    if raw is None:
        return None
    units = _safe_count(raw)
    if (
        not units
        or (isinstance(raw, float) and not raw.is_integer())
        or (isinstance(raw, str) and not raw.strip().isdecimal())
    ):
        return "минимальное количество не уточнено"
    return f"от {units} шт" if units >= 2 else None


def _extract_condition_label(product: dict[str, Any], *, signature: object = None, from_cart_sum: bool = False) -> str:
    """Keep all qualifications for this price. Neither a prefix nor a truncated label grants a rate."""
    minimum = _rebate_condition(product)
    parts: list[str] = []
    for field, labels in (
        ("cpd_labels", product.get("cpd_labels")),
        ("price_signature", [signature] if signature is not None else None),
        ("labels", product.get("labels")),
    ):
        if labels is None:
            continue
        if not isinstance(labels, list):
            return "условия не уточнены"
        for label in labels:
            raw = label.get("label") if field != "price_signature" and isinstance(label, dict) else label
            text = _clean_text(raw, max_len=80) if isinstance(raw, str) else None
            if field == "labels":  # General badges also contain unrelated text such as «От фермера».
                if not text or not _CONDITIONAL_SIG_RE.search(text):
                    continue
                text = text.lstrip("% ")
            if not text:
                return "условия не уточнены"
            if text != minimum and text not in parts:
                parts.append(text)
                if len("; ".join(parts)) > 80:
                    return "условия не уточнены"
    if minimum and not any(part.endswith(f"; {minimum}") for part in parts):
        parts.append(minimum)
    if from_cart_sum and "от суммы корзины" not in parts:
        parts.append("от суммы корзины")
    condition = "; ".join(parts) or "Х5 Клуб / акция"
    return condition if len(condition) <= 80 else "условия не уточнены"


def _is_available(product: dict[str, Any]) -> bool | None:
    avail = product.get("is_available")
    if isinstance(avail, bool):
        return avail
    stock_raw = product.get("stock_limit")
    if isinstance(stock_raw, str) and len(stock_raw) <= 32:
        val = _parse_float_str(stock_raw.strip())
        if val is None and stock_raw.strip() in {"0", "0.0", "0.00"}:
            return False
    return None


# START_CONTRACT: resolve_search_prices
# PURPOSE: Separate everyday single-unit price, strikethrough old price and conditional X5/promo price on search items.
# INPUTS: One v2 search product dict and resolved availability flag.
# OUTPUTS: (price_rub, old_price_rub, card_price_rub, promo_condition); all None when is_available is False.
# SIDE_EFFECTS: None.
# END_CONTRACT: resolve_search_prices
def resolve_search_prices(
    product: dict[str, Any],
    *,
    is_available: bool | None,
) -> tuple[float | None, float | None, float | None, str | None]:
    """Resolve ``(price_rub, old_price_rub, card_price_rub, promo_condition)`` for a search item."""
    if is_available is False:
        return None, None, None, None
    prices = product.get("prices")
    if not isinstance(prices, dict):
        return None, None, None, None

    regular = _safe_price(prices.get("regular"))
    discount = _safe_price(prices.get("discount"))
    cpd = _safe_price(prices.get("cpd_promo_price"))
    cart_sum = _safe_price(prices.get("cpd_promo_price_from_sum_cart"))

    if discount is not None:
        price_rub: float | None = discount
        old_price_rub: float | None = regular if (regular is not None and regular > discount) else None
    else:
        price_rub = regular
        old_price_rub = None

    card_price_rub: float | None = None
    promo_condition: str | None = None
    if cpd is not None:
        card_price_rub = cpd
        promo_condition = _extract_condition_label(product, from_cart_sum=False)
    elif cart_sum is not None:
        card_price_rub = cart_sum
        promo_condition = _extract_condition_label(product, from_cart_sum=True)

    return price_rub, old_price_rub, card_price_rub, promo_condition


# START_CONTRACT: resolve_card_prices
# PURPOSE: Separate everyday single-unit price, strikethrough old price and conditional price on v2 product cards.
# INPUTS: One v2 card product dict and resolved availability flag.
# OUTPUTS: (price_rub, old_price_rub, card_price_rub, promo_condition); all None when is_available is False.
# SIDE_EFFECTS: None.
# END_CONTRACT: resolve_card_prices
def resolve_card_prices(
    product: dict[str, Any],
    *,
    is_available: bool | None,
) -> tuple[float | None, float | None, float | None, str | None]:
    """Resolve ``(price_rub, old_price_rub, card_price_rub, promo_condition)`` for a product card."""
    if is_available is False:
        return None, None, None, None
    raw_prices = product.get("prices")
    if isinstance(raw_prices, dict):
        return resolve_search_prices(product, is_available=is_available)
    if not isinstance(raw_prices, list):
        return None, None, None, None

    rebate = _rebate_condition(product)
    has_promo_secondary = any(
        isinstance(entry, dict) and entry.get("placement_type") == "promotional_secondary" for entry in raw_prices
    )

    reg_primary: float | None = None
    reg_secondary: float | None = None
    uncond_promo: float | None = None
    card_price_rub: float | None = None
    promo_condition: str | None = None

    for entry in raw_prices:
        if not isinstance(entry, dict):
            continue
        val = _safe_price(entry.get("value"))
        if val is None:
            continue
        ptype = (_clean_text(entry.get("placement_type"), max_len=60) or "").lower()
        sig = _clean_text(entry.get("price_signature"), max_len=80) or ""

        is_cond = bool(
            (sig and _CONDITIONAL_SIG_RE.search(sig))
            or any(tok in ptype for tok in ("cpd", "club", "card", "loyalty"))
            or (ptype == "promotional_primary" and not sig and rebate is not None and not has_promo_secondary)
        )
        if is_cond:
            if card_price_rub is None or val < card_price_rub:
                card_price_rub = val
                promo_condition = _extract_condition_label(product, signature=entry.get("price_signature"))
        elif ptype == "regular_primary":
            reg_primary = val
        elif ptype == "regular_secondary":
            reg_secondary = val
        elif (sig and _SINGLE_UNIT_SIG_RE.search(sig)) or (
            ptype in {"promotional_primary", "promotional_secondary"} and uncond_promo is None
        ):
            uncond_promo = val

    # Also check separate prices_cpd field if upstream populates it.
    prices_cpd = product.get("prices_cpd")
    if isinstance(prices_cpd, dict):
        cpd_val = _safe_price(prices_cpd.get("value") or prices_cpd.get("price"))
        if cpd_val is not None and (card_price_rub is None or cpd_val < card_price_rub):
            card_price_rub = cpd_val
            promo_condition = _extract_condition_label(product, signature=prices_cpd.get("price_signature"))
    elif isinstance(prices_cpd, list):
        for entry in prices_cpd:
            if isinstance(entry, dict):
                cpd_val = _safe_price(entry.get("value") or entry.get("price"))
                if cpd_val is not None and (card_price_rub is None or cpd_val < card_price_rub):
                    card_price_rub = cpd_val
                    promo_condition = _extract_condition_label(product, signature=entry.get("price_signature"))

    if uncond_promo is not None:
        price_rub: float | None = uncond_promo
        ref = reg_secondary if reg_secondary is not None else reg_primary
        old_price_rub: float | None = ref if (ref is not None and ref > uncond_promo) else None
    elif reg_primary is not None:
        price_rub = reg_primary
        old_price_rub = None
    elif reg_secondary is not None:
        price_rub = reg_secondary
        old_price_rub = None
    else:
        price_rub = None
        old_price_rub = None

    return price_rub, old_price_rub, card_price_rub, promo_condition


# END_BLOCK_UNIT_AND_PRICES


# START_BLOCK_PUBLIC_PARSERS
def parse_search_products(search_result: dict[str, Any], *, limit: int = 50) -> list[PyaterochkaSearchItemOut]:
    """Map v2 search JSON (``{products: [...]}``) into typed search items."""
    raw_products = search_result.get("products") if isinstance(search_result, dict) else None
    if not isinstance(raw_products, list):
        return []
    out: list[PyaterochkaSearchItemOut] = []
    for prod in raw_products[: max(0, limit)]:
        if not isinstance(prod, dict):
            continue
        plu = _safe_plu(prod.get("plu"))
        avail = _is_available(prod)
        price_rub, old_price_rub, card_price_rub, promo_condition = resolve_search_prices(prod, is_available=avail)
        unit, is_weighted, weight_g, volume_ml, package_text = parse_unit_and_measure(prod)
        raw_rating = prod.get("rating")
        rating_obj: dict[str, Any] = raw_rating if isinstance(raw_rating, dict) else {}
        out.append(
            PyaterochkaSearchItemOut(
                product_id=plu,
                title=_clean_text(prod.get("name"), max_len=300),
                price_rub=price_rub,
                old_price_rub=old_price_rub,
                card_price_rub=card_price_rub,
                promo_condition=promo_condition,
                unit=unit,
                is_weighted=is_weighted,
                weight_g=weight_g,
                volume_ml=volume_ml,
                package_text=package_text,
                rating=_safe_rating(rating_obj.get("rating_average")),
                review_count=_safe_count(rating_obj.get("rates_count")),
                is_available=avail,
                url=build_card_url(plu) if plu else None,
                image_url=_normalize_image_url(prod),
            )
        )
    return out


def parse_card_product(
    product: Mapping[str, Any],
    *,
    requested_id: str,
    canonical_url: str,
    tier: str,
) -> tuple[PyaterochkaCardResponse, list[str]]:
    """Map one v2 product card dict into ``PyaterochkaCardResponse`` plus warnings."""
    if not isinstance(product, Mapping):
        raise ValueError("Pyaterochka card payload must be a JSON object")
    data: dict[str, Any] = product if isinstance(product, dict) else dict(product)
    raw_plu = data.get("plu")
    if raw_plu is not None:
        parsed_plu = _safe_plu(raw_plu)
        if parsed_plu is None or parsed_plu != requested_id:
            raise ValueError(f"Pyaterochka card PLU mismatch: expected {requested_id!r}, got {raw_plu!r}")
        plu = parsed_plu
    else:
        plu = requested_id
    title = _clean_text(data.get("name"), max_len=300)
    avail = _is_available(data)
    price_rub, old_price_rub, card_price_rub, promo_condition = resolve_card_prices(data, is_available=avail)
    unit, is_weighted, weight_g, volume_ml, package_text = parse_unit_and_measure(data)

    raw_rating = product.get("rating")
    rating_obj: dict[str, Any] = raw_rating if isinstance(raw_rating, dict) else {}
    rating = _safe_rating(rating_obj.get("rating_average"))
    review_count = _safe_count(rating_obj.get("rates_count"))

    brand: str | None = None
    attrs = product.get("attributes")
    if isinstance(attrs, list):
        for attr in attrs:
            if isinstance(attr, dict) and (_clean_text(attr.get("name"), max_len=60) or "").lower() == "бренд":
                brand = _clean_text(attr.get("value"), max_len=120)
                break

    category: str | None = None
    nav = product.get("navigation_section")
    if isinstance(nav, list):
        for sec in reversed(nav):
            if isinstance(sec, dict):
                cat = _clean_text(sec.get("name"), max_len=120)
                if cat:
                    category = cat
                    break

    nutrients: dict[str, str] = {}
    raw_nutrients = product.get("nutrients")
    if isinstance(raw_nutrients, list):
        for entry in raw_nutrients[:12]:
            if isinstance(entry, dict):
                k = _clean_text(entry.get("text"), max_len=40)
                v = _clean_text(entry.get("value"), max_len=40)
                if k and v:
                    nutrients[k] = v

    safe_url = page_link(canonical_url, SITE_BASE, PAGE_HOSTS) or build_card_url(plu)
    warnings: list[str] = []
    if avail is not False and price_rub is None:
        if card_price_rub is not None:
            warnings.append(
                "info:card_price_only: card exposes only a conditional X5 Club/promo price without an everyday "
                "single-unit price; price_rub kept null"
            )
        elif avail is True:
            warnings.append(
                "in_stock_no_price: card is available but no regular price was parsed — upstream shape may have moved"
            )
        else:
            warnings.append("no_card_price: card has no readable regular price and availability could not be verified")

    result = PyaterochkaCardResponse(
        product_id=plu,
        title=title,
        brand=brand,
        price_rub=price_rub,
        old_price_rub=old_price_rub,
        card_price_rub=card_price_rub,
        promo_condition=promo_condition,
        unit=unit,
        is_weighted=is_weighted,
        weight_g=weight_g,
        volume_ml=volume_ml,
        package_text=package_text,
        rating=rating,
        review_count=review_count,
        is_available=avail,
        category=category,
        ingredients=_clean_text(product.get("ingredients"), max_len=800),
        nutrients=nutrients,
        url=safe_url,
        image_url=_normalize_image_url(data),
        tier_used=tier,
    )
    return result, warnings


# END_BLOCK_PUBLIC_PARSERS
