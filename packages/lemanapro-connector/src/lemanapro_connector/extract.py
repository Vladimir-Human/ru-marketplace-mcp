"""Pure JS extractors, URL/ID validation, and DIY payload normalization for Lemana PRO (lemanapro.ru).

Zero network or browser I/O lives in this module. Both JS extractors splice
``mcp_core.dom.JS_HELPERS``, read ``window.INITIAL_STATE`` (falling back to inline
``<script>`` textContent for jsdom offline tests), perform ZERO price arithmetic in JS,
and ALWAYS return ``JSON.stringify({...})`` as required by ``mcp_core.kit.render_json``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Pure URL/article validation, JS_HELPERS-backed JSON.stringify extractors, and Python DIY normalization for Lemana PRO.
# SCOPE: Pure parsing and extractor source generation; no browser, HTTP, cache, or filesystem I/O.
# DEPENDS: mcp_core.dom, mcp_core.kit, mcp_core.resilience; stdlib html, re, urllib.parse, collections.abc, typing.
# LINKS: M-LEMANAPRO; M-DOM; M-KIT; M-RESILIENCE; R-LEMANAPRO-CONNECTOR; R-NO-FABRICATION; R-INPUT-TRUST; R-NAV-HOSTS.invariant; R-OUTPUT-PAGE-URLS.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# ALLOWED_HOSTS/PAGE_HOSTS/IMAGE_HOSTS/SITE_BASE: Strict host allowlist constants for lemanapro.ru.
# SEARCH_REQUIRED_FAMILIES: Required key families checked on extracted search payloads.
# strict_page_url_path: Validate scheme, host, default port, dots, userinfo, and control chars.
# extract_product_id: Extract positive numeric article id from bare id or strict lemanapro.ru URL.
# build_search_url/build_card_url: Construct safe canonical navigation URLs from validated inputs.
# SEARCH_EXTRACT_JS/CARD_EXTRACT_JS: JS extractors returning JSON.stringify({...}) strings.
# is_qrator_wall: Positive QRATOR/captcha wall detection without false positives.
# parse_search_payload/parse_card_payload: Pure Python normalization with dual-unit pricing and strict ID verification.
# END_MODULE_MAP

from __future__ import annotations

import html as html_lib
import re
import urllib.parse
from collections.abc import Mapping
from typing import Any

from mcp_core import resilience as R
from mcp_core.dom import JS_HELPERS
from mcp_core.kit import on_bot_check_page, page_link

# START_BLOCK_HOSTS_AND_URLS
SITE_BASE = "https://lemanapro.ru"
PAGE_HOSTS: tuple[str, ...] = ("lemanapro.ru", "www.lemanapro.ru")
ALLOWED_HOSTS: tuple[str, ...] = PAGE_HOSTS
IMAGE_HOSTS: tuple[str, ...] = ("cdn.lemanapro.ru", "lemanapro.ru", "www.lemanapro.ru")
SEARCH_URL = f"{SITE_BASE}/search/"
HOME_URL = f"{SITE_BASE}/"

SEARCH_REQUIRED_FAMILIES: tuple[tuple[str, ...], ...] = (
    ("products[].product_id",),
    ("products[].title",),
    ("products[].main_price",),
)

_BARE_ID_RE = re.compile(r"^[1-9]\d{5,11}$")
_PRODUCT_PATH_RE = re.compile(
    r"^/(?:product|set)/(?:[a-z0-9][a-z0-9_-]{0,240}-)?([1-9]\d{5,11})/?$",
    re.IGNORECASE,
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_MAX_SPECS = 80
_MAX_DESCRIPTION_CHARS = 2_000

_SORT_IDS: dict[str, str] = {
    "default": "",
    "price_asc": "1",
    "price_desc": "2",
    "rating": "9",
    "discount": "10",
}


_INVISIBLE_CHARS = frozenset(
    "\u00ad\u200b\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2060\u2061\u2062\u2063\u2064\ufeff"
    + "".join(chr(c) for c in range(0xFE00, 0xFE10))
)
_FULFILLMENT_KEYS: tuple[str, ...] = (
    "homeDeliveryEligible",
    "relayPointEligible",
    "storeDeliveryEligible",
    "pickupEligible",
    "deliveryEligible",
)


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch in _INVISIBLE_CHARS for ch in value)


def strict_page_url_path(raw: str, allowed_hosts: tuple[str, ...]) -> str | None:
    """Validate URL authority strictly (reject fetch-only API hosts, non-standard ports, dots, userinfo, controls)."""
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


def extract_product_id(product_id_or_url: str) -> str | None:
    """Extract positive numeric Lemana PRO article id from bare digits or strict lemanapro.ru URL."""
    if not isinstance(product_id_or_url, str) or _has_control_chars(product_id_or_url):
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


def build_search_url(query: str, *, page: int = 1, sort: str = "default") -> str:
    """Build canonical Lemana PRO search URL."""
    params = [f"q={urllib.parse.quote(query.strip())}"]
    if page > 1:
        params.append(f"page={page}")
    sort_id = _SORT_IDS.get(sort, "")
    if sort_id:
        params.append(f"sort={sort_id}")
    return f"{SEARCH_URL}?{'&'.join(params)}"


def build_card_url(product_id: str) -> str:
    """Rebuild safe navigation URL strictly from validated digits (redirects to canonical slug)."""
    return f"{SITE_BASE}/product/p-{product_id}/"


# END_BLOCK_HOSTS_AND_URLS


# START_BLOCK_JS_EXTRACTORS
_INIT_STATE_READER_JS = r"""
    const readInitStateKey = (key) => {
        try {
            if (window.INITIAL_STATE && window.INITIAL_STATE[key]) {
                return window.INITIAL_STATE[key];
            }
        } catch (e) {}
        const needle1 = 'window.INITIAL_STATE["' + key + '"]=';
        const needle2 = "window.INITIAL_STATE['" + key + "']=";
        for (const sc of document.querySelectorAll('script')) {
            const txt = sc.textContent || '';
            let idx = txt.indexOf(needle1);
            let needle = needle1;
            if (idx < 0) {
                idx = txt.indexOf(needle2);
                needle = needle2;
            }
            if (idx < 0) continue;
            const start = txt.indexOf('{', idx + needle.length);
            if (start < 0) continue;
            let depth = 0, inStr = false, esc = false, end = -1;
            for (let i = start; i < txt.length; i++) {
                const ch = txt[i];
                if (inStr) {
                    if (esc) { esc = false; }
                    else if (ch === '\\') { esc = true; }
                    else if (ch === '"') { inStr = false; }
                } else {
                    if (ch === '"') { inStr = true; }
                    else if (ch === '{') { depth++; }
                    else if (ch === '}') {
                        depth--;
                        if (depth === 0) { end = i + 1; break; }
                    }
                }
            }
            if (end > start) {
                try { return JSON.parse(txt.slice(start, end)); } catch (e) {}
            }
        }
        return null;
    };

    const detectQratorWall = (hasState) => {
        const pathname = (location && location.pathname) || '';
        const titleLow = (document.title || '').toLowerCase();
        if (pathname.startsWith('/xpvnsulc/') || pathname.startsWith('/__qrator/')) return true;
        if (document.querySelector('script[src*="/__qrator/"], script[src*="qauth"], #captcha-holder, #captcha_root')) {
            return true;
        }
        if (!hasState && (titleLow.includes('доступ ограничен') || titleLow.includes('qrator') || titleLow.includes('captcha'))) {
            return true;
        }
        return false;
    };
"""

_SEARCH_EXTRACT_TEMPLATE = """
() => {
    //__SHARED_HELPERS__
    //__INIT_STATE_READER__
    const plpState = readInitStateKey('plp');
    const qratorWall = detectQratorWall(!!plpState);
    const prodsRoot = plpState && plpState.plp && plpState.plp.plp && plpState.plp.plp.products
        ? plpState.plp.plp.products
        : null;

    const ratingsMap = {};
    const rawRatings = prodsRoot && prodsRoot.ratings && Array.isArray(prodsRoot.ratings.data)
        ? prodsRoot.ratings.data
        : [];
    for (const r of rawRatings) {
        if (r && r.productId) {
            ratingsMap[String(r.productId)] = {
                rating: r.rating !== undefined ? r.rating : null,
                review_count: r.reviewNumber !== undefined ? r.reviewNumber : null,
            };
        }
    }

    const rawList = prodsRoot && Array.isArray(prodsRoot.productsData) ? prodsRoot.productsData : [];
    const products = [];
    for (const it of rawList.slice(0, 48)) {
        if (!it || typeof it !== 'object') continue;
        const pid = it.productId ? String(it.productId) : '';
        const pr = it.price && typeof it.price === 'object' ? it.price : {};
        const rat = ratingsMap[pid] || {};
        const photo = it.mediaMainPhoto && typeof it.mediaMainPhoto === 'object'
            ? (it.mediaMainPhoto.desktop || it.mediaMainPhoto.tablet || it.mediaMainPhoto.mobile || null)
            : null;
        products.push({
            product_id: pid,
            title: it.displayedName || null,
            brand: it.brand || null,
            main_price: pr.main_price !== undefined ? pr.main_price : null,
            previous_price: pr.previous_price !== undefined ? pr.previous_price : null,
            main_uom_rus: pr.main_uom_rus || pr.main_uom || null,
            additional_price: pr.additional_price !== undefined ? pr.additional_price : null,
            previous_additional_price: pr.previous_additional_price !== undefined ? pr.previous_additional_price : null,
            additional_uom_rus: pr.additional_uom_rus || pr.additional_uom || null,
            club_price: pr.pro_price !== undefined ? pr.pro_price : (pr.club_price !== undefined ? pr.club_price : null),
            eligibility: it.eligibility && typeof it.eligibility === 'object' ? it.eligibility : null,
            rating: rat.rating !== undefined ? rat.rating : null,
            review_count: rat.review_count !== undefined ? rat.review_count : null,
            url: it.productLink || null,
            image: photo,
        });
    }

    const totalCount = prodsRoot && typeof prodsRoot.productsCount === 'number' ? prodsRoot.productsCount : null;
    const emptyNotice = !qratorWall && !!prodsRoot && products.length === 0 && totalCount === 0;

    return JSON.stringify({
        has_state: !!prodsRoot,
        qrator_wall: qratorWall,
        empty_notice: emptyNotice,
        total_count: totalCount,
        products: products,
        page_url: (location && location.href) || '',
        page_title: document.title || '',
    });
}
"""

_CARD_EXTRACT_TEMPLATE = """
() => {
    //__SHARED_HELPERS__
    //__INIT_STATE_READER__
    const pdpState = readInitStateKey('pdp');
    const qratorWall = detectQratorWall(!!pdpState);
    const pdpRoot = pdpState && pdpState.pdp && pdpState.pdp.pdp ? pdpState.pdp.pdp : null;
    const statusCode = pdpRoot && pdpRoot.pageModel && pdpRoot.pageModel.model
        ? pdpRoot.pageModel.model.statusCode
        : null;
    const info = pdpRoot && pdpRoot.product && pdpRoot.product.info ? pdpRoot.product.info : null;
    const revTotal = pdpRoot && pdpRoot.reviews && pdpRoot.reviews.reviews && pdpRoot.reviews.reviews.rating
        ? pdpRoot.reviews.reviews.rating.total
        : null;
    const pr = info && info.price && typeof info.price === 'object' ? info.price : {};
    const chars = info && Array.isArray(info.characteristics)
        ? info.characteristics.slice(0, 80).map(c => ({
            label: c && c.description ? String(c.description) : '',
            value: c && c.value !== undefined && c.value !== null ? String(c.value) : '',
        }))
        : [];
    const canonicalEl = document.querySelector('link[rel="canonical"]');
    const canonicalUrl = (canonicalEl && canonicalEl.getAttribute('href')) || (info && info.productLink) || '';
    const notFound = !qratorWall && (
        statusCode === 404
        || (!info && /страница не найдена|товар не найден|404/i.test((document.title || '') + ' ' + (cleanText(document.querySelector('h1')) || '')))
    );

    let image = null;
    if (info && info.mediaMainPhoto && typeof info.mediaMainPhoto === 'object') {
        image = info.mediaMainPhoto.desktop || info.mediaMainPhoto.mobile || null;
    }

    return JSON.stringify({
        has_state: !!info,
        qrator_wall: qratorWall,
        not_found: notFound,
        status_code: statusCode,
        product_id: info && info.productId ? String(info.productId) : null,
        title: info && info.displayedName ? String(info.displayedName) : null,
        description: info && info.marketingDescription ? String(info.marketingDescription) : '',
        main_price: pr.main_price !== undefined ? pr.main_price : null,
        previous_price: pr.previous_price !== undefined ? pr.previous_price : null,
        main_uom_rus: pr.main_uom_rus || pr.main_uom || null,
        additional_price: pr.additional_price !== undefined ? pr.additional_price : null,
        previous_additional_price: pr.previous_additional_price !== undefined ? pr.previous_additional_price : null,
        additional_uom_rus: pr.additional_uom_rus || pr.additional_uom || null,
        club_price: pr.pro_price !== undefined ? pr.pro_price : (pr.club_price !== undefined ? pr.club_price : null),
        eligibility: info && info.eligibility && typeof info.eligibility === 'object' ? info.eligibility : null,
        rating: revTotal && revTotal.score !== undefined ? revTotal.score : null,
        review_count: revTotal && revTotal.count !== undefined ? revTotal.count : null,
        characteristics: chars,
        canonical_url: canonicalUrl,
        image: image,
        page_url: (location && location.href) || '',
        page_title: document.title || '',
    });
}
"""

SEARCH_EXTRACT_JS = _SEARCH_EXTRACT_TEMPLATE.replace("//__SHARED_HELPERS__", JS_HELPERS).replace(
    "//__INIT_STATE_READER__", _INIT_STATE_READER_JS
)
CARD_EXTRACT_JS = _CARD_EXTRACT_TEMPLATE.replace("//__SHARED_HELPERS__", JS_HELPERS).replace(
    "//__INIT_STATE_READER__", _INIT_STATE_READER_JS
)
# END_BLOCK_JS_EXTRACTORS


# START_BLOCK_PURE_NORMALIZATION
def _scalar_id(value: object) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return ""


def is_qrator_wall(data: Mapping[str, Any]) -> bool:
    """Require positive QRATOR/captcha wall evidence."""
    if data.get("qrator_wall") is True:
        return True
    if on_bot_check_page(data.get("page_url")):
        return True
    if not data.get("has_state"):
        raw_title = data.get("page_title")
        title = raw_title.lower() if isinstance(raw_title, str) else ""
        if "доступ ограничен" in title or "qrator" in title:
            return True
    return False


def _clean_text(value: object) -> str:
    text = R.flatten_text(value)
    if not text:
        return ""
    stripped = _HTML_TAG_RE.sub(" ", text)
    return _WS_RE.sub(" ", html_lib.unescape(stripped)).strip()


def _resolve_in_stock(eligibility: object) -> bool | None:
    if not isinstance(eligibility, Mapping) or not eligibility:
        return None
    channel_bools = [eligibility[k] for k in _FULFILLMENT_KEYS if isinstance(eligibility.get(k), bool)]
    if channel_bools:
        return any(channel_bools)
    web = eligibility.get("webEligible")
    if isinstance(web, bool):
        return web
    return None


def _resolve_prices(
    raw: Mapping[str, Any],
    *,
    in_stock: bool | None,
) -> tuple[float | None, str, float | None, int | None, float | None, str, float | None, float | None]:
    """Normalize primary + secondary DIY unit prices and separate club prices; OOS clears all."""
    if in_stock is False:
        return None, "", None, None, None, "", None, None

    price_rub = R.coerce_price(raw.get("main_price"))
    price_unit = _clean_text(raw.get("main_uom_rus"))
    prev_cand = R.coerce_price(raw.get("previous_price"))
    old_price = prev_cand if (price_rub is not None and prev_cand is not None and prev_cand > price_rub) else None

    discount_pct: int | None = None
    if price_rub is not None and old_price is not None and old_price > price_rub:
        pct = round((1.0 - price_rub / old_price) * 100)
        discount_pct = pct if pct > 0 else None

    sec_price = R.coerce_price(raw.get("additional_price"))
    sec_unit = _clean_text(raw.get("additional_uom_rus")) if sec_price is not None else ""
    sec_prev_cand = R.coerce_price(raw.get("previous_additional_price"))
    sec_old = (
        sec_prev_cand if (sec_price is not None and sec_prev_cand is not None and sec_prev_cand > sec_price) else None
    )

    club_price = R.coerce_price(raw.get("club_price"))
    if price_rub is not None and club_price is not None and club_price >= price_rub:
        club_price = None
    return price_rub, price_unit, old_price, discount_pct, sec_price, sec_unit, sec_old, club_price


def _normalize_rating(raw_rating: object, review_count: int | None) -> float | None:
    if review_count == 0:
        return None
    val = R.coerce_rating(raw_rating)
    return round(val, 2) if (val is not None and val > 0) else None


def parse_search_row(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ValueError(f"expected product row, got {type(raw).__name__}")
    pid = _scalar_id(raw.get("product_id"))
    in_stock = _resolve_in_stock(raw.get("eligibility"))
    price_rub, price_unit, old_price, disc_pct, sec_price, sec_unit, sec_old, club_price = _resolve_prices(
        raw, in_stock=in_stock
    )
    review_count = R.coerce_int(raw.get("review_count"))
    if review_count is not None and review_count < 0:
        review_count = None
    rating = _normalize_rating(raw.get("rating"), review_count)

    return {
        "product_id": pid,
        "title": _clean_text(raw.get("title")),
        "brand": _clean_text(raw.get("brand")),
        "price_rub": price_rub,
        "price_unit": price_unit,
        "old_price_rub": old_price,
        "discount_percent": disc_pct,
        "secondary_price_rub": sec_price,
        "secondary_price_unit": sec_unit,
        "secondary_old_price_rub": sec_old,
        "club_price_rub": club_price,
        "rating": rating,
        "review_count": review_count,
        "in_stock": in_stock,
        "url": page_link(raw.get("url"), SITE_BASE, PAGE_HOSTS),
        "image": page_link(raw.get("image"), "https://cdn.lemanapro.ru", IMAGE_HOSTS),
    }


def parse_search_payload(payload: Any) -> dict[str, Any]:
    """Parse extracted Lemana PRO search JSON dict."""
    if not isinstance(payload, Mapping):
        raise ValueError(f"expected search payload object, got {type(payload).__name__}")
    if payload.get("has_state") is not True:
        raise ValueError("Lemana PRO search page missing INITIAL_STATE['plp'] products payload")
    raw_items = payload.get("products")
    if not isinstance(raw_items, list):
        raise ValueError("Lemana PRO search payload missing 'products' list")
    items = [parse_search_row(row) for row in raw_items]
    total = R.coerce_int(payload.get("total_count"))
    if total is not None and total < 0:
        total = None
    return {"items": items, "total_available": total, "empty_notice": payload.get("empty_notice") is True}


def parse_card_payload(payload: Any, *, requested_id: str, fallback_url: str) -> dict[str, Any]:
    """Parse extracted Lemana PRO card payload and strictly verify returned product_id."""
    if not isinstance(payload, Mapping):
        raise ValueError(f"expected card payload object, got {type(payload).__name__}")
    if payload.get("not_found") is True:
        return {"status": "not_found"}
    if payload.get("has_state") is not True:
        raise ValueError("Lemana PRO card page missing INITIAL_STATE['pdp'] product info")

    returned_id = _scalar_id(payload.get("product_id"))
    if returned_id != requested_id:
        raise ValueError(f"returned product_id {returned_id!r} does not match requested {requested_id!r}")

    title = _clean_text(payload.get("title"))
    if not title:
        raise ValueError(f"Lemana PRO card {requested_id} missing title")

    in_stock = _resolve_in_stock(payload.get("eligibility"))
    price_rub, price_unit, old_price, disc_pct, sec_price, sec_unit, sec_old, club_price = _resolve_prices(
        payload, in_stock=in_stock
    )
    review_count = R.coerce_int(payload.get("review_count"))
    if review_count is not None and review_count < 0:
        review_count = None
    rating = _normalize_rating(payload.get("rating"), review_count)

    specs: list[dict[str, str]] = []
    brand = ""
    raw_chars = payload.get("characteristics")
    if isinstance(raw_chars, list):
        for ch in raw_chars[:_MAX_SPECS]:
            if isinstance(ch, Mapping):
                lbl = _clean_text(ch.get("label"))
                val = _clean_text(ch.get("value"))
                if lbl and val:
                    specs.append({"label": lbl, "value": val})
                    if lbl.lower() == "бренд" and not brand:
                        brand = val

    canonical = (
        page_link(payload.get("canonical_url"), SITE_BASE, PAGE_HOSTS)
        or page_link(payload.get("page_url"), SITE_BASE, PAGE_HOSTS)
        or fallback_url
    )

    return {
        "status": "ok",
        "product_id": returned_id,
        "title": title,
        "brand": brand,
        "price_rub": price_rub,
        "price_unit": price_unit,
        "old_price_rub": old_price,
        "discount_percent": disc_pct,
        "secondary_price_rub": sec_price,
        "secondary_price_unit": sec_unit,
        "secondary_old_price_rub": sec_old,
        "club_price_rub": club_price,
        "rating": rating,
        "review_count": review_count,
        "in_stock": in_stock,
        "description": _clean_text(payload.get("description"))[:_MAX_DESCRIPTION_CHARS],
        "specs": specs,
        "url": canonical,
        "image": page_link(payload.get("image"), "https://cdn.lemanapro.ru", IMAGE_HOSTS),
    }


# END_BLOCK_PURE_NORMALIZATION
