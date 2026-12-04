"""Pure DOM extractors, URL/ID validation and tile/card parsing for VseInstrumenti.ru.

Zero network, browser, or filesystem I/O lives in this module. All JavaScript
extractors splice ``mcp_core.dom.JS_HELPERS``, read ``textContent`` (never
``innerText``), perform NO arithmetic in the browser, and explicitly return
``JSON.stringify({...})`` strings as required by ``mcp_core.kit.render_json``.

Live observations verified 2026-12-04 on www.vseinstrumenti.ru:
  * Anonymous HTTP to ``/`` and ``/search/?what=...`` returns HTTP 403 (~1.9 KB)
    with ServicePipe ``x-sp-crid`` and ``<noscript><meta http-equiv="refresh"
    content="0; url=/exhkqyad"></noscript>``; ``robots.txt`` returns 307 setting
    ``spid``/``spst``.
  * Inside warm Chrome CDP, ``/search/?what=<utf8>`` either stays on ``/search/``
    or redirects on ``www.vseinstrumenti.ru`` to a category listing
    ``/category/.../#searchQuery=...``, both rendering ``[data-qa="products-tile"]``
    with ``data-any-offer-id="<digits>"``.
  * Empty search pages still render a ``[data-qa="cart-recently-viewed-products-content"]``
    carousel containing ``[data-qa="products-tile"]`` WITHOUT ``data-any-offer-id``;
    those recommendation rails MUST be excluded on both search and card pages.
  * Out-of-stock tiles carry ``[data-qa="product-vertical-not-available"]``
    («Нет в наличии») and ``[data-qa="product-subscribe-at-availability-button"]``
    while STILL rendering a historical «Последняя цена» inside
    ``[data-qa="product-price-current"]``. When ``is_available is False``,
    ``price_rub``, ``old_price_rub`` and ``discount_percent`` MUST be ``None``.
  * Product cards redirect cleanly from ``/product/x-<offer_id>/`` to canonical
    ``/product/<slug>-<offer_id>/``; the displayed ``Код товара`` (``sku_code``)
    can differ from the URL offer ID (``product_id``) and passing a display code
    hits soft 404 (``[data-qa="not-found-error-to-main"]``).
  * Card buy blocks include SberSpasibo bonus text («Начислим 242 бонуса»),
    savings badges («Выгода 3 309 ₽»), B2B promo banners («-10% для бизнеса»),
    installment buttons («4 платежа по 6 070 ₽»), and courier fees («от 490 ₽»);
    all are excluded from everyday ``price_rub``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Pure URL/ID validation, DOM extractor JS and Python normalization for VseInstrumenti.ru.
# SCOPE: Pure parsing and extractor source generation; no browser, HTTP, cache or filesystem I/O.
# DEPENDS: mcp_core.dom, mcp_core.kit, mcp_core.resilience; models_output; stdlib re,typing,urllib.parse.
# LINKS: M-VSEINSTRUMENTI; M-VSEINSTRUMENTI-EXTRACT; M-DOM; M-KIT; M-RESILIENCE; R-VSEINSTRUMENTI-CONNECTOR; R-NO-FABRICATION; R-INPUT-TRUST.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# extract_product_id: Strictly validate bare positive offer IDs or PAGE_HOSTS /product/...-<id>/ URLs with standard ports.
# build_search_url: Build canonical UTF-8 /search/?what=... URL.
# build_card_url: Rebuild safe canonical /product/x-<id>/ navigation URL from validated digits only.
# SEARCH_EXTRACT_JS: Shared-helper JS extractor for VseInstrumenti search grids, empty notices and ServicePipe walls.
# CARD_EXTRACT_JS: Scoped JS extractor for VseInstrumenti product cards, JSON-LD metadata and soft-404 pages.
# is_servicepipe_wall: Detect positive ServicePipe /xpvnsulc/, /exhkqyad or JS-loader wall markers.
# is_card_not_found: Detect explicit soft-404 card pages without mistaking recommendation tiles for cards.
# parse_rating_text: Parse star rating text (0..5) via coerce_rating, refusing counts.
# tile_prices: Compute everyday price_rub, old_price_rub and discount_percent, clearing stale OOS prices.
# search_item_from_tile: Map one extracted search tile onto VseinstrumentiSearchItemOut.
# card_from_payload: Map one extracted card payload onto VseinstrumentiCardResponse with strict product_id match.
# END_MODULE_MAP

from __future__ import annotations

import re
import urllib.parse
from collections.abc import Mapping
from typing import Any

from mcp_core import resilience as R
from mcp_core.dom import JS_HELPERS, prices_from_tile, title_from_tile
from mcp_core.kit import on_bot_check_page, page_link, url_on_hosts

from vseinstrumenti_connector.models_output import (
    VseinstrumentiCardResponse,
    VseinstrumentiSearchItemOut,
    VseinstrumentiSpecOut,
)

# START_BLOCK_HOSTS_AND_URLS
PAGE_HOSTS: tuple[str, ...] = ("www.vseinstrumenti.ru", "vseinstrumenti.ru")
ALLOWED_HOSTS: tuple[str, ...] = PAGE_HOSTS
IMAGE_HOSTS: tuple[str, ...] = ("cdn.vseinstrumenti.ru", "www.vseinstrumenti.ru", "vseinstrumenti.ru")
SITE_BASE = "https://www.vseinstrumenti.ru"
SEARCH_URL = f"{SITE_BASE}/search/"
HOME_URL = f"{SITE_BASE}/"

# URL offer IDs on VseInstrumenti are positive decimal integers (observed live:
# 4..8 digits such as 1712, 51470, 795282, 964589, 18575400; allow 3..12 digits, no leading zero).
_ID_DIGITS = r"[1-9]\d{2,11}"
_SAFE_SEG = r"(?!\.{1,2}(?:/|$))[A-Za-z0-9._-]+"
_PRODUCT_PATH_RE = re.compile(rf"^/product/{_SAFE_SEG}-({_ID_DIGITS})/?$", re.I)
_BARE_ID_RE = re.compile(rf"^{_ID_DIGITS}$")
_RATING_HEAD_RE = re.compile(r"^\s*(\d(?:[.,]\d{1,2})?)\b")
_REVIEW_PARENS_RE = re.compile(r"\(\s*([\d\s\u00a0\u2009\u202f]+)\s*(?:отзыв\w*)?\s*\)", re.I)
_SKU_CODE_RE = re.compile(r"(?:Код\s+товара\s*:\s*)?(\d{3,12})", re.I)
_NOT_FOUND_RE = re.compile(r"страница не найдена|товар не найден|ошибка 404", re.I)
_MAX_SPECS = 60
_MAX_DESCRIPTION_CHARS = 2_000


def _has_control_or_invisible(value: str) -> bool:
    for ch in value:
        cp = ord(ch)
        if cp < 0x20 or cp == 0x7F or cp in (0xAD, 0xFEFF):
            return True
        if 0x200B <= cp <= 0x200F or 0x202A <= cp <= 0x202E or 0x2060 <= cp <= 0x206F or 0xFE00 <= cp <= 0xFE0F:
            return True
    return False


def _has_control_or_ws(value: str) -> bool:
    return _has_control_or_invisible(value) or any(ch.isspace() for ch in value)


def _safe_id_str(raw: Any) -> str | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        if raw <= 0 or raw.bit_length() > 64:
            return None
        return str(raw)
    if isinstance(raw, str):
        return raw.strip() or None
    return None


def _strict_host_port_ok(raw_url: str, hosts: tuple[str, ...]) -> urllib.parse.SplitResult | None:
    """Validate explicit/schemeless URL strictly on ``hosts`` with standard ports and clean host syntax."""
    if not raw_url or _has_control_or_ws(raw_url) or "\\" in raw_url:
        return None
    candidate = raw_url
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", candidate):
        if candidate.startswith("//") or "://" in candidate:
            return None
        candidate = "https://" + candidate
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
    # Extract raw host before optional :port to reject leading, trailing, or doubled dots.
    raw_host = parts.netloc.split(":", 1)[0].lower()
    if not raw_host or raw_host.startswith(".") or raw_host.endswith(".") or ".." in raw_host:
        return None
    if raw_host not in {h.lower() for h in hosts}:
        return None
    if not url_on_hosts(candidate, hosts):
        return None
    return parts


# START_CONTRACT: extract_product_id
# PURPOSE: Extract a validated positive numeric VseInstrumenti URL offer ID from a bare ID or PAGE_HOSTS product URL.
# INPUTS: Caller-supplied raw string (bare digits or vseinstrumenti.ru product URL/path).
# OUTPUTS: Validated positive digit string (3..12 digits, no leading zero), or None on malformed/off-host/port/traversal input.
# SIDE_EFFECTS: None.
# END_CONTRACT: extract_product_id
def extract_product_id(raw: str) -> str | None:
    """Pull the numeric URL offer ID out of a vseinstrumenti.ru product URL or bare ID."""
    if not isinstance(raw, str) or _has_control_or_invisible(raw):
        return None
    cleaned = raw.strip(" ")
    if not cleaned or _has_control_or_ws(cleaned) or ".." in cleaned or "%2e" in cleaned.lower():
        return None
    if _BARE_ID_RE.fullmatch(cleaned):
        return cleaned
    if cleaned.startswith("/"):
        if cleaned.startswith("//") or "\\" in cleaned:
            return None
        try:
            path = urllib.parse.urlsplit(cleaned).path
        except ValueError:
            return None
    else:
        parts = _strict_host_port_ok(cleaned, PAGE_HOSTS)
        if parts is None:
            return None
        path = parts.path
    match = _PRODUCT_PATH_RE.fullmatch(path)
    return match.group(1) if match else None


def build_search_url(query: str) -> str:
    """Build the canonical VseInstrumenti.ru search URL (UTF-8 query)."""
    return f"{SEARCH_URL}?what={urllib.parse.quote_plus(query.strip())}"


def build_card_url(product_id: str) -> str:
    """Rebuild the canonical safe navigation URL from validated numeric digits only."""
    return f"{SITE_BASE}/product/x-{product_id}/"


# END_BLOCK_HOSTS_AND_URLS


# START_BLOCK_JS_EXTRACTORS
_SEARCH_EXTRACT_TEMPLATE = """
() => {
    //__SHARED_HELPERS__
    const docs = [document];
    for (const frame of document.querySelectorAll('iframe')) {
        try {
            if (frame.contentDocument) docs.push(frame.contentDocument);
        } catch (e) {
            // Cross-origin frame: never ours to read.
        }
    }

    const pathname = (location && location.pathname) || '';
    const h1Text = cleanText(document.querySelector('h1')) || '';
    const noscriptHtml = Array.from(document.querySelectorAll('noscript'))
        .map(el => el.textContent || el.innerHTML || '').join(' ');
    const servicepipeWall = pathname.startsWith('/xpvnsulc/')
        || pathname.startsWith('/exhkqyad')
        || /url=\\/(?:exhkqyad|xpvnsulc)/i.test(noscriptHtml)
        || /разверните картинку правильно/i.test(h1Text)
        || docs.some(doc => !!doc.querySelector(
            'script[src*="servicepipe.tech"], script[src*="sp_rotated_captcha"], '
            + '#id_spinner, js-challenge-loader, #id_captcha_frame_div, #captcha-holder, #captcha_root'
        ));

    const RAIL_SEL = [
        '[data-qa="cart-recently-viewed-products-content"]',
        '[data-qa="cart-personal-products-content"]',
        '[data-qa*="recently-viewed"]',
        '[data-qa*="recommend"]',
        'aside',
    ].join(', ');
    const inRail = (el) => {
        for (let n = el; n; n = n.parentElement) {
            if (n.matches && n.matches(RAIL_SEL)) return true;
        }
        return false;
    };

    const ID_RE = /\\/product\\/[^?#\\/]+-([1-9]\\d{2,11})\\/?(?:$|[?#])/i;
    const DROP_PRICE_NOISE = [
        '[data-qa="product-price-old-value"]',
        '[data-qa="product-price-discount"]',
        '[data-qa="product-rating"]',
        '[data-qa="product-code-value"]',
        '[data-qa="product-availability"]',
        '[data-qa="product-checkout-installment-button"]',
        '[class*="bonus"]',
        '[class*="credit"]',
        '[class*="installment"]',
        's',
        'del',
    ];

    const emptyEl = document.querySelector('[data-qa="search-description"]');
    const emptyText = cleanText(emptyEl) || '';
    const hasEmptyBanner = /ничего не нашлось|не найдено|по вашему запросу .* ничего/i.test(emptyText);

    const tiles = [];
    const seenTile = new Set();
    for (const doc of docs) {
        for (const t of doc.querySelectorAll('[data-qa="products-tile"][data-any-offer-id]')) {
            if (inRail(t)) continue;
            if (!seenTile.has(t)) { seenTile.add(t); tiles.push(t); }
        }
    }
    if (!tiles.length && !hasEmptyBanner) {
        for (const doc of docs) {
            for (const t of doc.querySelectorAll('[data-qa="products-tile"]')) {
                if (inRail(t)) continue;
                if (!seenTile.has(t)) { seenTile.add(t); tiles.push(t); }
            }
        }
    }

    const out = [];
    const seenId = new Set();
    for (const tile of tiles) {
        const nameEl = tile.querySelector('a[data-qa="product-name"]') || tile.querySelector('a[href*="/product/"]');
        if (!nameEl) continue;
        const rawHref = nameEl.href || nameEl.getAttribute('href') || '';
        const idMatch = rawHref.match(ID_RE);
        const offerAttr = (tile.getAttribute('data-any-offer-id') || '').trim();
        const pid = /^[1-9]\\d{2,11}$/.test(offerAttr) ? offerAttr : (idMatch ? idMatch[1] : null);
        if (!pid || seenId.has(pid)) continue;
        seenId.add(pid);

        const title = cleanText(nameEl) || (nameEl.getAttribute('title') || '').trim() || null;
        const codeEl = tile.querySelector('[data-qa="product-code-value"]');
        const skuCode = cleanText(codeEl);

        const oosBadge = tile.querySelector(
            '[data-qa="product-vertical-not-available"], [data-qa="product-subscribe-at-availability-button"]'
        );
        const cartBtn = tile.querySelector('[data-qa="product-add-to-cart-button"], [data-qa="product-one-click"]');
        const availEl = tile.querySelector('[data-qa="product-availability"]');
        const availabilityText = cleanText(availEl);
        const tileText = cleanText(tile) || '';

        let available = null;
        if (oosBadge || /нет в наличии|снят с производства|снят с продажи|последняя цена|узнать о поступлении/i.test(tileText)) {
            available = false;
        } else if (cartBtn || /в магазинах|со склада|только самовывоз|в наличии|в корзину|купить/i.test(availabilityText || '')) {
            available = true;
        }

        const priceEl = tile.querySelector('[data-qa="product-price-current"]');
        const oldEl = tile.querySelector('[data-qa="product-price-old-value"]');
        const priceScope = tile.cloneNode(true);
        for (const sel of DROP_PRICE_NOISE) {
            for (const node of priceScope.querySelectorAll(sel)) node.remove();
        }
        const priceTexts = available === false ? {attached: [], other: []} : priceTextsIn(priceScope);

        const ratingEl = tile.querySelector('[data-qa="product-rating"]');
        const ratingSpan = ratingEl ? ratingEl.querySelector('span') : null;
        const reviewP = ratingEl ? ratingEl.querySelector('p') : null;
        const ratingText = cleanText(ratingSpan) || cleanText(ratingEl);
        const reviewCountText = cleanText(reviewP);

        const imgEl = tile.querySelector('img[src]');
        const imgUrl = imgEl ? (imgEl.getAttribute('src') || null) : null;

        out.push({
            product_id: pid,
            sku_code: skuCode,
            title: title,
            price_meta: null,
            price_text: available === false ? null : cleanText(priceEl),
            old_price_text: available === false ? null : cleanText(oldEl),
            old_price_marked: true,
            price_texts: priceTexts,
            rating_text: ratingText,
            review_count_text: reviewCountText,
            is_available: available,
            availability_text: availabilityText,
            url: rawHref.split('#')[0].split('?')[0],
            image_url: imgUrl,
        });
        if (out.length >= 48) break;
    }

    const emptyNotice = !out.length && !servicepipeWall && hasEmptyBanner;

    return JSON.stringify({
        items: out,
        title: document.title || '',
        page_url: (location && location.href) || '',
        empty_notice: emptyNotice,
        servicepipe_wall: servicepipeWall,
    });
}
"""

_CARD_EXTRACT_TEMPLATE = """
() => {
    //__SHARED_HELPERS__
    const pathname = (location && location.pathname) || '';
    const rawH1 = document.querySelector('h1[data-qa="get-product-title"], [data-qa="product-card-header"] h1, h1');
    const h1Text = cleanText(rawH1) || '';
    const noscriptHtml = Array.from(document.querySelectorAll('noscript'))
        .map(el => el.textContent || el.innerHTML || '').join(' ');
    const servicepipeWall = pathname.startsWith('/xpvnsulc/')
        || pathname.startsWith('/exhkqyad')
        || /url=\\/(?:exhkqyad|xpvnsulc)/i.test(noscriptHtml)
        || /разверните картинку правильно/i.test(h1Text)
        || !!document.querySelector(
            'script[src*="servicepipe.tech"], script[src*="sp_rotated_captcha"], '
            + '#id_spinner, js-challenge-loader, #id_captcha_frame_div, #captcha-holder, #captcha_root'
        );

    const RAIL_SEL = [
        '[data-qa="cart-personal-products-content"]',
        '[data-qa="cart-recently-viewed-products-content"]',
        '[data-qa="flying-cart-navigation"]',
        '[data-qa="products-tile"]',
        '[data-qa="reviews"]',
        '[data-qa="review-item"]',
        'aside',
    ].join(', ');
    const inRail = (el) => {
        for (let n = el; n; n = n.parentElement) {
            if (n.matches && n.matches(RAIL_SEL)) return true;
        }
        return false;
    };

    const notFoundBtn = document.querySelector('[data-qa="not-found-error-to-main"]');
    const rawPriceBlock = document.querySelector('[data-qa="product-price"]');
    const priceBlock = rawPriceBlock && !inRail(rawPriceBlock) ? rawPriceBlock : null;
    const rawTitle = rawH1 && !inRail(rawH1) && !servicepipeWall ? cleanText(rawH1) : null;

    let ldProduct = null;
    for (const s of document.querySelectorAll('script[type="application/ld+json"]')) {
        try {
            const parsed = JSON.parse(s.textContent || '');
            const list = Array.isArray(parsed) ? parsed : [parsed];
            for (const entry of list) {
                if (entry && entry['@type'] === 'Product') { ldProduct = entry; break; }
            }
            if (ldProduct) break;
        } catch (e) {
            // Ignore malformed JSON-LD blocks.
        }
    }

    const notFound = !servicepipeWall && (
        !!notFoundBtn
        || (!priceBlock && !ldProduct && /страница не найдена|ошибка 404/i.test((document.title || '') + ' ' + (cleanText(document.body) || '').slice(0, 600)))
    );

    const canonicalEl = document.querySelector('link[rel="canonical"]');
    const canonicalUrl = (canonicalEl && canonicalEl.getAttribute('href')) || (location && location.href) || '';
    const ID_RE = /\\/product\\/[^?#\\/]+-([1-9]\\d{2,11})\\/?(?:$|[?#])/i;
    const idMatch = canonicalUrl.match(ID_RE) || ((location && location.href) || '').match(ID_RE);
    const productId = notFound ? null : (idMatch ? idMatch[1] : null);

    const codeEl = document.querySelector('[data-qa="product-code"]');
    const skuCode = codeEl && !inRail(codeEl) ? cleanText(codeEl) : null;

    const ldOffers = ldProduct && ldProduct.offers
        ? (Array.isArray(ldProduct.offers) ? ldProduct.offers[0] : ldProduct.offers)
        : null;
    const ldAvail = ldOffers && typeof ldOffers.availability === 'string' ? ldOffers.availability : '';
    const ldPrice = ldOffers && ldOffers.price !== undefined && ldOffers.price !== null ? String(ldOffers.price) : null;

    const availEl = document.querySelector('[data-qa="availability-info"], [data-qa="product-availability"]');
    const availabilityText = availEl && !inRail(availEl) ? cleanText(availEl) : null;
    const priceBlockText = priceBlock ? (cleanText(priceBlock) || '') : '';
    const oosEl = document.querySelector(
        '[data-qa="product-vertical-not-available"], [data-qa="product-subscribe-at-availability-button"]'
    );
    const buyBtn = priceBlock
        ? priceBlock.querySelector('[data-qa="add-to-cart-btn"], [data-qa="product-one-click"]')
        : null;

    let available = null;
    if (/OutOfStock|Discontinued|SoldOut/i.test(ldAvail)
        || (oosEl && !inRail(oosEl))
        || /нет в наличии|снят с производства|снят с продажи|последняя цена|узнать о поступлении/i.test(priceBlockText)) {
        available = false;
    } else if (/InStock/i.test(ldAvail) || buyBtn || /в магазинах|со склада|в наличии|самовывоз/i.test(availabilityText || '')) {
        available = true;
    }

    const priceNowEl = priceBlock ? priceBlock.querySelector('[data-qa="price-now"]') : null;
    const priceOldEl = priceBlock ? priceBlock.querySelector('[data-qa="price-old"]') : null;
    let priceTexts = {attached: [], other: []};
    if (priceBlock && available !== false && !notFound) {
        const cleanBuy = priceBlock.cloneNode(true);
        const dropSels = [
            '[data-qa="price-old"]',
            '[data-qa="price-discount"]',
            '[data-qa="product-checkout-installment-button"]',
            '[data-qa="promocode-copy-btn"]',
            '[data-qa="courier-delivery-price"]',
            '[class*="bonus"]',
            '[class*="credit"]',
            '[class*="installment"]',
            's',
            'del',
        ];
        for (const sel of dropSels) {
            for (const node of cleanBuy.querySelectorAll(sel)) node.remove();
        }
        priceTexts = priceTextsIn(cleanBuy);
    }

    const ldAgg = ldProduct && ldProduct.aggregateRating ? ldProduct.aggregateRating : null;
    const ratingBtn = document.querySelector('[data-qa="reviews-rating-above-btn"]');
    const ratingBtnText = ratingBtn && !inRail(ratingBtn) ? cleanText(ratingBtn) : null;
    const ratingText = ldAgg && ldAgg.ratingValue !== undefined && ldAgg.ratingValue !== null
        ? String(ldAgg.ratingValue)
        : ratingBtnText;
    const reviewCountText = ldAgg && (ldAgg.reviewCount !== undefined || ldAgg.ratingCount !== undefined)
        ? String(ldAgg.reviewCount !== undefined ? ldAgg.reviewCount : ldAgg.ratingCount)
        : ratingBtnText;

    const brandName = ldProduct && ldProduct.brand
        ? (typeof ldProduct.brand === 'string' ? ldProduct.brand : (ldProduct.brand.name || null))
        : null;
    const modelName = ldProduct && typeof ldProduct.model === 'string' ? ldProduct.model : null;
    const description = ldProduct && typeof ldProduct.description === 'string' ? ldProduct.description : null;

    let imageUrl = null;
    if (ldProduct && ldProduct.image) {
        imageUrl = Array.isArray(ldProduct.image) ? (ldProduct.image[0] || null) : String(ldProduct.image);
    }

    const specs = [];
    if (ldProduct && Array.isArray(ldProduct.additionalProperty)) {
        for (const prop of ldProduct.additionalProperty) {
            if (!prop || !prop.name || prop.value === undefined || prop.value === null) continue;
            specs.push({name: String(prop.name).trim(), value: String(prop.value).trim()});
            if (specs.length >= 60) break;
        }
    }

    const title = notFound ? null : (rawTitle || (ldProduct && typeof ldProduct.name === 'string' ? ldProduct.name : null));

    return JSON.stringify({
        product_id: productId,
        sku_code: skuCode,
        title: title,
        brand: brandName,
        model: modelName,
        price_meta: available === false || notFound ? null : ldPrice,
        price_text: available === false || notFound ? null : cleanText(priceNowEl),
        old_price_text: available === false || notFound ? null : cleanText(priceOldEl),
        old_price_marked: true,
        price_texts: priceTexts,
        rating_text: ratingText,
        review_count_text: reviewCountText,
        is_available: available,
        availability_text: availabilityText,
        description: description,
        specs: specs,
        canonical_url: canonicalUrl,
        page_url: (location && location.href) || '',
        page_title: document.title || '',
        image_url: imageUrl,
        not_found: notFound,
        servicepipe_wall: servicepipeWall,
    });
}
"""

SEARCH_EXTRACT_JS = _SEARCH_EXTRACT_TEMPLATE.replace("//__SHARED_HELPERS__", JS_HELPERS)
CARD_EXTRACT_JS = _CARD_EXTRACT_TEMPLATE.replace("//__SHARED_HELPERS__", JS_HELPERS)
# END_BLOCK_JS_EXTRACTORS


# START_BLOCK_PURE_NORMALIZATION
def is_servicepipe_wall(data: dict[str, Any]) -> bool:
    """Require positive ServicePipe wall/captcha evidence, never a blank title."""
    if data.get("servicepipe_wall") is True:
        return True
    page_url = data.get("page_url")
    if on_bot_check_page(page_url):
        return True
    if isinstance(page_url, str) and "/exhkqyad" in page_url.lower():
        return True
    title_key = "page_title" if "page_title" in data else "title"
    title = str(data.get(title_key) or "").lower()
    return "доступ ограничен" in title or "servicepipe" in title


def is_card_not_found(payload: dict[str, Any]) -> bool:
    """Detect explicit 404 / not-found card pages without mistaking decoy tiles for cards."""
    if payload.get("not_found") is True:
        return True
    price, _old, _disc = tile_prices(payload)
    avail = payload.get("is_available")
    is_available = avail if isinstance(avail, bool) else None
    if price is None and is_available is None:
        for key in ("title", "page_title"):
            value = payload.get(key)
            if isinstance(value, str) and _NOT_FOUND_RE.search(value):
                return True
    return False


def parse_rating_text(raw: Any) -> float | None:
    """Parse a positive 0..5 star rating string (``'4.7'``, ``'4.7 (526 отзывов)'``); unrated/0 -> None."""
    if raw is None or isinstance(raw, bool):
        return None
    val: float | None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        val = R.coerce_rating(text)
        if val is None and (head := _RATING_HEAD_RE.match(text)):
            val = R.coerce_rating(head.group(1))
    else:
        val = R.coerce_rating(raw)
    return val if (val is not None and val > 0.0) else None


def _normalize_rating_pair(rating: float | None, review_count: int | None) -> tuple[float | None, int | None]:
    """Ensure unrated / zero-review items never report a synthetic rating."""
    if rating is not None and (rating <= 0.0 or review_count == 0):
        rating = None
    return rating, review_count


def parse_review_count(raw: Any) -> int | None:
    """Parse review count from ``'(526)'``, ``'4.8 (1290 отзывов)'``, or an int/digit string."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        if paren := _REVIEW_PARENS_RE.search(text):
            count = R.coerce_count(paren.group(1))
            return count if count is not None and count >= 0 else None
        count = R.coerce_count(text)
        return count if count is not None and count >= 0 else None
    return None


def parse_sku_code(raw: Any) -> str | None:
    """Normalize displayed Код товара digits (e.g. 'Код товара: 15894524' -> '15894524')."""
    text = R.flatten_text(raw)
    if not text:
        return None
    if m := _SKU_CODE_RE.search(text):
        return m.group(1)
    return None


def _normalize_image_url(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    link = page_link(raw, "https://cdn.vseinstrumenti.ru", IMAGE_HOSTS)
    return link or None


def _compute_discount_percent(price: float | None, old_price: float | None) -> int | None:
    if price is None or old_price is None or old_price <= price or old_price <= 0:
        return None
    pct = round((1.0 - price / old_price) * 100)
    return pct if 1 <= pct <= 99 else None


# START_CONTRACT: tile_prices
# PURPOSE: Extract everyday price_rub, strikethrough old_price_rub and discount_percent, clearing stale OOS prices.
# INPUTS: Extracted search tile or card payload mapping.
# OUTPUTS: (price_rub, old_price_rub, discount_percent); all None when is_available is False or missing.
# SIDE_EFFECTS: None.
# END_CONTRACT: tile_prices
def tile_prices(tile: dict[str, Any]) -> tuple[float | None, float | None, int | None]:
    """Return ``(price_rub, old_price_rub, discount_percent)`` enforcing R-NO-FABRICATION."""
    if tile.get("is_available") is False:
        return None, None, None
    price, old_price = prices_from_tile(tile)
    if price is None:
        return None, None, None
    discount = _compute_discount_percent(price, old_price)
    return price, old_price, discount


def search_item_from_tile(tile: dict[str, Any]) -> VseinstrumentiSearchItemOut:
    """Map one extracted search tile onto the public wire model."""
    price, old_price, discount = tile_prices(tile)
    raw_url = tile.get("url")
    norm_url = (
        page_link(raw_url, SITE_BASE, ALLOWED_HOSTS)
        if isinstance(raw_url, str) and raw_url.strip()
        else ("" if raw_url == "" else None)
    )
    pid = _safe_id_str(tile.get("product_id"))
    if pid and not _BARE_ID_RE.fullmatch(pid):
        pid = extract_product_id(pid)
    avail = tile.get("is_available")
    is_available = avail if isinstance(avail, bool) else None
    avail_text = R.flatten_text(tile.get("availability_text")) or None
    rating, review_count = _normalize_rating_pair(
        parse_rating_text(tile.get("rating_text")),
        parse_review_count(tile.get("review_count_text")),
    )
    return VseinstrumentiSearchItemOut(
        product_id=pid or None,
        sku_code=parse_sku_code(tile.get("sku_code")),
        title=title_from_tile(tile),
        price_rub=price,
        old_price_rub=old_price,
        discount_percent=discount,
        rating=rating,
        review_count=review_count,
        is_available=is_available,
        availability_text=avail_text,
        url=norm_url,
        image_url=_normalize_image_url(tile.get("image_url")),
    )


def _normalize_specs(raw_specs: Any) -> list[VseinstrumentiSpecOut]:
    if not isinstance(raw_specs, list):
        return []
    out: list[VseinstrumentiSpecOut] = []
    for entry in raw_specs[:_MAX_SPECS]:
        if not isinstance(entry, dict):
            continue
        label = R.flatten_text(entry.get("name"))
        value = R.flatten_text(entry.get("value"))
        if label and value:
            out.append(VseinstrumentiSpecOut(label=label, value=value))
    return out


# START_CONTRACT: card_from_payload
# PURPOSE: Map extracted card payload onto VseinstrumentiCardResponse and strictly verify returned product_id.
# INPUTS: Extracted card dict, requested_id, fallback_url, tier string.
# OUTPUTS: (VseinstrumentiCardResponse, warnings); raises ValueError on returned product_id mismatch.
# SIDE_EFFECTS: None.
# END_CONTRACT: card_from_payload
def card_from_payload(
    payload: Mapping[str, Any],
    *,
    requested_id: str,
    fallback_url: str,
    tier: str,
) -> tuple[VseinstrumentiCardResponse, list[str]]:
    """Map one extracted card payload onto ``VseinstrumentiCardResponse`` plus warnings."""
    if not isinstance(payload, Mapping):
        raise ValueError("VseInstrumenti card payload must be a JSON object")
    data: dict[str, Any] = payload if isinstance(payload, dict) else dict(payload)
    canonical = page_link(data.get("canonical_url"), SITE_BASE, ALLOWED_HOSTS)
    if not canonical:
        canonical = page_link(data.get("page_url"), SITE_BASE, ALLOWED_HOSTS) or fallback_url

    cand = _safe_id_str(data.get("product_id"))
    extracted_pid: str | None = cand if (cand and _BARE_ID_RE.fullmatch(cand)) else None
    if extracted_pid is None:
        extracted_pid = extract_product_id(canonical)
    if extracted_pid is None or extracted_pid != requested_id:
        raise ValueError(f"card product_id mismatch: requested {requested_id!r}, got {extracted_pid!r}")

    title = title_from_tile(data)
    price, old_price, discount = tile_prices(data)
    avail = payload.get("is_available")
    is_available = avail if isinstance(avail, bool) else None

    warnings: list[str] = []
    if is_available is False:
        warnings.append("info:out_of_stock: product is currently out of stock (prices cleared to None)")
    elif price is None:
        if is_available is True:
            warnings.append(
                "in_stock_no_price: card is available but no regular price block matched — "
                "the buy-block layout may have moved; verify manually"
            )
        else:
            warnings.append(
                "no_card_price: card has no readable regular price and availability could not be verified — "
                "the buy-block layout may have moved; verify manually"
            )

    raw_desc = R.flatten_text(payload.get("description"))
    description = raw_desc[:_MAX_DESCRIPTION_CHARS] if raw_desc else None
    rating, review_count = _normalize_rating_pair(
        parse_rating_text(payload.get("rating_text")),
        parse_review_count(payload.get("review_count_text")),
    )
    result = VseinstrumentiCardResponse(
        product_id=extracted_pid,
        sku_code=parse_sku_code(payload.get("sku_code")),
        title=title,
        brand=R.flatten_text(payload.get("brand")) or None,
        model=R.flatten_text(payload.get("model")) or None,
        price_rub=price,
        old_price_rub=old_price,
        discount_percent=discount,
        rating=rating,
        review_count=review_count,
        is_available=is_available,
        availability_text=R.flatten_text(payload.get("availability_text")) or None,
        description=description,
        specs=_normalize_specs(payload.get("specs")),
        url=canonical,
        image_url=_normalize_image_url(payload.get("image_url")),
        tier_used=tier,
    )
    return result, warnings


# END_BLOCK_PURE_NORMALIZATION
