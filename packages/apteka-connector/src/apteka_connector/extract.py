"""Pure DOM extractors, URL/ID validation and tile/card parsing for Apteka.ru.

Zero network or browser I/O lives in this module. JavaScript extractors splice
``mcp_core.dom.JS_HELPERS`` and perform NO arithmetic in the browser: they
return raw display strings and JSON-LD payloads for Python's ``coerce_price``,
``coerce_int`` and ``coerce_rating`` to enforce ``R-NO-FABRICATION``.

Live observations captured 2026-12-04 (apteka.ru):
  * Plain anonymous HTTP hits QRATOR (HTTP 302 -> ``err.apteka.ru/432`` and
    HTTP 432 on ``api.apteka.ru``); real Chrome over CDP renders cleanly.
  * Search tiles grouping multiple dosages/pack sizes display ``от X ₽`` —
    those populate ``min_price_rub`` with ``is_from_price=True`` and keep
    ``price_rub=None`` so a multi-variant minimum is never confused with a
    concrete pack price.
  * Empty search pages render ``Увы, ничего не найдено`` followed by a
    ``.SearchNotFound`` popular-items promo carousel; the extractor rejects
    everything inside ``.SearchNotFound``.
  * Product cards embed ``schema.org/Product`` JSON-LD whose ``offers`` array
    lists ALL dosage variants (e.g. 200 mg OutOfStock alongside 400 mg InStock).
    Card parsing matches strictly the offer whose URL carries the requested
    24-hex SKU id and cross-checks ``.product-panel-purchase`` (ignoring
    ``.NeuroCard`` recommendations).
  * Reviewer personal author names are omitted at parse time (R-NO-PERSONAL-DATA),
    and clinical indication text is excluded.
"""
# START_MODULE_CONTRACT
# PURPOSE: Pure URL/SKU validation, JS_HELPERS DOM extractors and Python parsers for Apteka.ru.
# SCOPE: Pure parsing and extractor source generation; no browser, HTTP, cache or filesystem I/O.
# DEPENDS: mcp_core.dom, mcp_core.kit, mcp_core.resilience; apteka_connector.models_output; stdlib collections.abc,json,math,re,typing,urllib.parse.
# LINKS: M-APTEKA; M-APTEKA-EXTRACT; M-DOM; M-KIT; M-RESILIENCE; R-NO-FABRICATION; R-NO-PERSONAL-DATA; R-NAV-HOSTS.invariant.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# extract_product_id: Validate 24-hex Apteka.ru SKU id or host-checked /product/...-<24hex>/ URL.
# build_search_url: Build canonical https://apteka.ru/search/?q=... navigation URL.
# build_card_url: Rebuild safe canonical https://apteka.ru/product/<24hex>/ navigation URL.
# SEARCH_EXTRACT_JS: Shared-helper JS extractor for Apteka.ru search tiles and Qrator/empty markers.
# CARD_EXTRACT_JS: Scoped JS extractor for Apteka.ru product cards (JSON-LD + buy panel + attributes).
# is_qrator_wall: Detect Qrator 432 / err.apteka.ru / captcha challenge pages.
# is_card_not_found: Detect Apteka.ru 404 product pages.
# search_items_from_payload: Normalize extracted search tiles with honest 'от X ₽' vs concrete price separation.
# card_from_payload: Match exact requested SKU offer from JSON-LD/buy-panel and omit reviewer PII.
# END_MODULE_MAP

from __future__ import annotations

import json
import math
import re
import urllib.parse
from collections.abc import Mapping
from typing import Any

from mcp_core import resilience as R
from mcp_core.dom import JS_HELPERS, prices_from_tile
from mcp_core.kit import on_bot_check_page, page_link, url_on_hosts

from apteka_connector.models_output import (
    AptekaCardResponse,
    AptekaReviewOut,
    AptekaSearchItemOut,
)

# START_BLOCK_HOSTS_AND_URLS
SITE_BASE = "https://apteka.ru"
ALLOWED_HOSTS: tuple[str, ...] = ("apteka.ru", "www.apteka.ru")
SEARCH_URL = f"{SITE_BASE}/search/"
HOME_URL = f"{SITE_BASE}/"

_HEX24_RE = re.compile(r"^[0-9a-f]{24}$", re.IGNORECASE)
_HEX24_IN_URL_RE = re.compile(r"(?:^|[-/])([0-9a-f]{24})(?:[/?#]|$)", re.IGNORECASE)
_PRODUCT_PATH_RE = re.compile(r"^/product/(?:[a-z0-9._-]+-)?([0-9a-f]{24})/?$", re.IGNORECASE)
_TOTAL_NUM_RE = re.compile(r"(\d[\d\s\xa0]*)\s+товар", re.IGNORECASE)


def extract_product_id(raw: str) -> str | None:
    """Validate a 24-hex Apteka.ru SKU id or host-checked ``/product/...`` URL."""
    text = (raw or "").strip()
    if (
        not text
        or "\\" in text
        or ".." in text
        or "%2e" in text.lower()
        or any(ord(c) < 0x20 or ord(c) == 0x7F for c in text)
    ):
        return None
    if _HEX24_RE.fullmatch(text):
        low = text.lower()
        return None if set(low) == {"0"} else low
    if not url_on_hosts(text, ALLOWED_HOSTS, allow_schemeless=True):
        return None
    try:
        parts = urllib.parse.urlsplit(text)
        if not parts.scheme and "//" not in text:
            parts = urllib.parse.urlsplit("https://" + text)
    except ValueError:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    if "\\" in parts.path or ".." in parts.path:
        return None
    match = _PRODUCT_PATH_RE.fullmatch(parts.path)
    if not match:
        return None
    pid = match.group(1).lower()
    return None if set(pid) == {"0"} else pid


def build_search_url(query: str) -> str:
    """Build the canonical Apteka.ru search URL."""
    return f"{SEARCH_URL}?q={urllib.parse.quote_plus(query.strip())}"


def build_card_url(product_id: str) -> str:
    """Rebuild the safe canonical product navigation URL from a validated 24-hex id."""
    return f"{SITE_BASE}/product/{product_id}/"


# END_BLOCK_HOSTS_AND_URLS


# START_BLOCK_JS_EXTRACTORS
_SEARCH_EXTRACT_TEMPLATE = """
() => {
    //__SHARED_HELPERS__
    const href = (location && location.href) || '';
    const host = (location && location.hostname) || '';
    const titleText = document.title || '';
    const bodyText = cleanText(document.body) || '';
    const qratorWall = host === 'err.apteka.ru'
        || /err\\.apteka\\.ru/i.test(href)
        || /\\b432\\b/.test(titleText)
        || /qrator/i.test(titleText);

    const emptyBanner = /увы,\\s*ничего не найдено/i.test(bodyText)
        || !!document.querySelector('.SearchNotFound');

    const totalMatch = bodyText.match(/(\\d[\\d\\s\\u00a0]*)\\s+товар/i);
    const totalText = totalMatch ? totalMatch[0] : '';

    const ID_RE = /\\/product\\/(?:[a-z0-9._-]+-)?([0-9a-f]{24})\\/?$/i;
    const items = [];
    const seen = new Set();

    for (const card of document.querySelectorAll('.catalog-card')) {
        if (card.closest('.SearchNotFound')) continue;
        const link = card.querySelector('a.catalog-card__name, a.catalog-card__link, a[href*="/product/"]');
        if (!link) continue;
        const rawHref = link.getAttribute('href') || '';
        const idMatch = rawHref.match(ID_RE);
        if (!idMatch) continue;
        const productId = idMatch[1].toLowerCase();
        if (seen.has(productId)) continue;
        seen.add(productId);

        const slug = rawHref.replace(/^\\/product\\//i, '').replace(/\\/+$/, '');
        const nameEl = card.querySelector('.catalog-card__name');
        const vendorEl = card.querySelector('.catalog-card__vendor');
        const ratingEl = card.querySelector('.CardRating');
        const variants = Array.from(card.querySelectorAll('.CardVariants__list a'))
            .map(el => cleanText(el))
            .filter(Boolean);

        const summaryEl = card.querySelector('.card-price__summary');
        const summaryRaw = summaryEl ? cleanText(summaryEl) : '';
        const hasFrom = summaryEl
            ? (/^от/i.test(summaryRaw) || Array.from(summaryEl.querySelectorAll('span')).some(s => /^от$/i.test(cleanText(s))))
            : false;
        const priceDisplay = summaryRaw.replace(/^от\\s*/i, '').trim();
        const priceTexts = summaryEl ? priceTextsIn(summaryEl) : { attached: [], other: [] };

        const oldEl = card.querySelector('.card-price__nodisc .UiMoney');
        const oldPriceText = oldEl ? cleanText(oldEl) : '';
        const discEl = card.querySelector('.card-price__nodisc .discobadge');
        const discountText = discEl ? cleanText(discEl) : '';
        const imgEl = card.querySelector('img');
        const imgSrc = imgEl ? (imgEl.getAttribute('src') || '') : '';

        items.push({
            product_id: productId,
            slug,
            title: cleanText(nameEl) || (link.getAttribute('title') || link.getAttribute('aria-label') || ''),
            brand: cleanText(vendorEl) || '',
            variants,
            is_from_price: hasFrom,
            price_text: priceDisplay,
            price_texts: priceTexts,
            old_price_text: oldPriceText,
            discount_text: discountText,
            rating_text: cleanText(ratingEl) || '',
            href: rawHref,
            image_url: imgSrc,
        });
    }

    return JSON.stringify({
        url: href,
        page_title: titleText,
        qrator_wall: qratorWall,
        empty_banner: emptyBanner,
        total_text: totalText,
        items,
    });
}
"""

_CARD_EXTRACT_TEMPLATE = """
() => {
    //__SHARED_HELPERS__
    const href = (location && location.href) || '';
    const host = (location && location.hostname) || '';
    const titleText = document.title || '';
    const h1Text = cleanText(document.querySelector('h1.ViewProductPage__title, h1')) || '';
    const qratorWall = host === 'err.apteka.ru'
        || /err\\.apteka\\.ru/i.test(href)
        || /\\b432\\b/.test(titleText)
        || /qrator/i.test(titleText);
    const notFound = /ошибка\\s*404|страница не найдена/i.test(titleText + ' ' + h1Text);

    let productJsonLd = '';
    for (const sc of document.querySelectorAll('script[type="application/ld+json"]')) {
        const raw = sc.textContent || '';
        if (raw.includes('"@type":"Product"') || raw.includes('"@type": "Product"')) {
            productJsonLd = raw;
            break;
        }
    }

    const panel = document.querySelector('.product-panel-purchase');
    const panelPriceEl = panel ? panel.querySelector('.product-panel-purchase__big-price') : null;
    const panelPriceText = panelPriceEl ? cleanText(panelPriceEl) : '';
    const panelPriceTexts = panelPriceEl ? priceTextsIn(panelPriceEl) : { attached: [], other: [] };
    const basketBtn = panel ? panel.querySelector('.PurchaseButton') : null;
    const basketStatus = basketBtn ? (basketBtn.getAttribute('data-basket-status') || '') : '';

    const attrs = {};
    for (const dl of document.querySelectorAll('dl')) {
        if (dl.closest('.NeuroCard')) continue;
        const dt = cleanText(dl.querySelector('dt'));
        const dd = cleanText(dl.querySelector('dd'));
        if (dt && dd && !attrs[dt]) attrs[dt] = dd;
    }

    return JSON.stringify({
        url: href,
        page_title: titleText,
        h1: h1Text,
        qrator_wall: qratorWall,
        not_found: notFound,
        product_json_ld: productJsonLd,
        panel_price_text: panelPriceText,
        panel_price_texts: panelPriceTexts,
        basket_status: basketStatus,
        attrs,
    });
}
"""

SEARCH_EXTRACT_JS = _SEARCH_EXTRACT_TEMPLATE.replace("//__SHARED_HELPERS__", JS_HELPERS)
CARD_EXTRACT_JS = _CARD_EXTRACT_TEMPLATE.replace("//__SHARED_HELPERS__", JS_HELPERS)
# END_BLOCK_JS_EXTRACTORS


# START_BLOCK_WALL_AND_NORMALIZERS
def is_qrator_wall(data: Mapping[str, Any]) -> bool:
    """Detect Qrator 432 / err.apteka.ru or generic bot-check pages."""
    if data.get("qrator_wall"):
        return True
    url = str(data.get("url") or "")
    if "err.apteka.ru" in url.lower():
        return True
    return on_bot_check_page(url)


def is_card_not_found(data: Mapping[str, Any]) -> bool:
    """Detect explicit Apteka.ru 404 pages."""
    if data.get("not_found"):
        return True
    title = str(data.get("page_title") or "").lower()
    return "ошибка 404" in title or "страница не найдена" in title


def _https_url_or_none(raw: Any) -> str | None:
    text = R.flatten_text(raw)
    if not text:
        return None
    try:
        parts = urllib.parse.urlsplit(text)
    except ValueError:
        return None
    return text if parts.scheme == "https" and bool(parts.hostname) else None


def _positive_rating(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        try:
            val = float(raw)
        except OverflowError:
            return None
    else:
        s = str(raw).strip().replace(",", ".")
        if not s or len(s) > 40:
            return None
        try:
            val = float(s)
        except (ValueError, OverflowError):
            return None
    if not math.isfinite(val) or val <= 0:
        return None
    return R.coerce_rating(round(val, 2))


def _tile_price(tile: Mapping[str, Any]) -> float | None:
    price_text = R.flatten_text(tile.get("price_text"))
    parsed = R.coerce_price(price_text) if price_text else None
    if parsed is not None:
        return parsed
    raw_texts = tile.get("price_texts")
    if isinstance(raw_texts, Mapping):
        cur, _old = prices_from_tile({"price_texts": dict(raw_texts)})
        return cur
    return None


def search_items_from_payload(
    payload: Mapping[str, Any],
) -> tuple[list[AptekaSearchItemOut], int | None, bool, list[str]]:
    """Convert raw JS search extractor payload into typed items, total, empty flag and warnings."""
    if not isinstance(payload, Mapping):
        raise ValueError("Apteka.ru search payload must be a JSON object")
    is_empty = bool(payload.get("empty_banner"))
    raw_items = payload.get("items")
    if not isinstance(raw_items, list):
        raise ValueError("Apteka.ru search payload is missing 'items' array")

    total_m = _TOTAL_NUM_RE.search(str(payload.get("total_text") or ""))
    total = R.coerce_int(total_m.group(1)) if total_m else (0 if is_empty else None)
    if is_empty and not raw_items:
        return [], total or 0, True, []

    items: list[AptekaSearchItemOut] = []
    warnings: list[str] = []
    seen: set[str] = set()
    for entry in raw_items:
        if not isinstance(entry, Mapping):
            continue
        pid = extract_product_id(str(entry.get("product_id") or ""))
        title = R.flatten_text(entry.get("title"))
        if not pid or not title or pid in seen:
            continue
        seen.add(pid)
        min_p = _tile_price(entry)
        is_from = bool(entry.get("is_from_price"))
        concrete_p = None if is_from else min_p
        old_p = R.coerce_price(entry.get("old_price_text"))
        if old_p is not None and (min_p is None or old_p <= min_p):
            old_p = None
        disc = R.coerce_int(entry.get("discount_text"))
        if disc is not None and not (1 <= disc <= 99):
            disc = None
        href = R.flatten_text(entry.get("href")) or f"/product/{pid}/"
        raw_variants = entry.get("variants")
        variants = [v for v in (R.flatten_text(x) for x in raw_variants) if v] if isinstance(raw_variants, list) else []
        items.append(
            AptekaSearchItemOut(
                product_id=pid,
                slug=R.flatten_text(entry.get("slug")) or pid,
                title=title,
                brand=R.flatten_text(entry.get("brand")),
                variants=variants,
                price_rub=concrete_p,
                min_price_rub=min_p,
                is_from_price=is_from,
                old_price_rub=old_p,
                discount_percent=disc,
                rating=_positive_rating(entry.get("rating_text")),
                url=page_link(href, SITE_BASE, ALLOWED_HOSTS) or None,
                image_url=_https_url_or_none(entry.get("image_url")),
            )
        )
    return items, total, is_empty, warnings


def _match_sku_offer(raw_offers: Any, expected_id: str) -> Mapping[str, Any] | None:
    """Select ONLY the JSON-LD Offer whose URL carries ``expected_id`` (never a sibling dosage)."""
    if isinstance(raw_offers, Mapping):
        raw_list: list[Any] = [raw_offers]
    elif isinstance(raw_offers, list):
        raw_list = raw_offers
    else:
        return None
    target = expected_id.lower()
    for offer in raw_list:
        if not isinstance(offer, Mapping):
            continue
        url = str(offer.get("url") or "").lower()
        if target and target in url:
            return offer
    if len(raw_list) == 1 and isinstance(raw_list[0], Mapping):
        only_url = str(raw_list[0].get("url") or "").lower()
        embedded = _HEX24_IN_URL_RE.search(only_url)
        if embedded is None or embedded.group(1).lower() == target:
            return raw_list[0]
    return None


def _extract_ld_props(raw_props: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    if isinstance(raw_props, list):
        for entry in raw_props:
            if not isinstance(entry, Mapping):
                continue
            key = R.flatten_text(entry.get("name"))
            val = R.flatten_text(entry.get("value"))
            if key and val and key not in out:
                out[key] = val
    return out


def _parse_ld_reviews(raw_reviews: Any, limit: int = 10) -> list[AptekaReviewOut]:
    """Parse JSON-LD reviews while strictly omitting personal author names (R-NO-PERSONAL-DATA)."""
    if not isinstance(raw_reviews, list):
        return []
    out: list[AptekaReviewOut] = []
    for entry in raw_reviews:
        if not isinstance(entry, Mapping):
            continue
        text = R.flatten_text(entry.get("reviewBody"))
        date = R.flatten_text(entry.get("datePublished"))
        rr = entry.get("reviewRating")
        rating = _positive_rating(rr.get("ratingValue")) if isinstance(rr, Mapping) else None
        if not any((text, rating is not None)):
            continue
        out.append(AptekaReviewOut(rating=rating, date=date, text=text))
        if len(out) >= limit:
            break
    return out


def card_from_payload(payload: Mapping[str, Any], *, expected_id: str) -> tuple[AptekaCardResponse, list[str]]:
    """Parse scoped Apteka.ru card payload into ``AptekaCardResponse`` matched to ``expected_id``."""
    if not isinstance(payload, Mapping):
        raise ValueError("Apteka.ru card payload must be a JSON object")
    raw_ld = str(payload.get("product_json_ld") or "").strip()
    ld_obj: Mapping[str, Any] = {}
    if raw_ld:
        try:
            parsed_ld = json.loads(raw_ld)
            if isinstance(parsed_ld, Mapping):
                ld_obj = parsed_ld
        except json.JSONDecodeError:
            pass

    title = R.flatten_text(payload.get("h1")) or R.flatten_text(ld_obj.get("name"))
    if not title:
        raise ValueError("Apteka.ru card payload is missing product title")

    expected_norm = expected_id.lower()
    raw_ld_sku = R.flatten_text(ld_obj.get("sku"))
    ld_sku = extract_product_id(raw_ld_sku) if raw_ld_sku else None
    if ld_sku is not None and ld_sku != expected_norm:
        raise ValueError(f"Apteka.ru card SKU mismatch: expected {expected_norm}, got {ld_sku}")
    sku = expected_norm
    warnings: list[str] = []
    props = _extract_ld_props(ld_obj.get("additionalProperty"))
    raw_attrs = payload.get("attrs")
    attrs: Mapping[str, Any] = raw_attrs if isinstance(raw_attrs, Mapping) else {}

    matched_offer = _match_sku_offer(ld_obj.get("offers"), sku)
    in_stock: bool | None = None
    price_rub: float | None = None
    old_price_rub: float | None = None
    offer_url: str | None = None

    if matched_offer is not None:
        avail = str(matched_offer.get("availability") or "")
        if "InStock" in avail:
            in_stock = True
        elif "OutOfStock" in avail:
            in_stock = False
        offer_url = page_link(str(matched_offer.get("url") or ""), SITE_BASE, ALLOWED_HOSTS) or None
        if in_stock is not False:
            price_rub = R.coerce_price(matched_offer.get("price"))
        specs = matched_offer.get("priceSpecification")
        if isinstance(specs, list):
            for spec in specs:
                if isinstance(spec, Mapping) and "StrikethroughPrice" in str(spec.get("priceType") or ""):
                    cand_old = R.coerce_price(spec.get("price"))
                    if cand_old is not None and price_rub is not None and cand_old > price_rub:
                        old_price_rub = cand_old

    if in_stock is None:
        bs = str(payload.get("basket_status") or "").lower()
        if bs == "available":
            in_stock = True
        elif bs in ("unavailable", "out_of_stock", "absent"):
            in_stock = False

    if price_rub is None and in_stock is not False:
        panel_text = R.flatten_text(payload.get("panel_price_text"))
        price_rub = R.coerce_price(panel_text) if panel_text else None
        if price_rub is None and isinstance(payload.get("panel_price_texts"), Mapping):
            price_rub, _old = prices_from_tile({"price_texts": dict(payload["panel_price_texts"])})

    if price_rub is None and in_stock is not False:
        warnings.append("no_price: Apteka.ru card returned no readable price for the requested SKU")

    raw_agg = ld_obj.get("aggregateRating")
    agg: Mapping[str, Any] = raw_agg if isinstance(raw_agg, Mapping) else {}
    review_count = R.coerce_int(agg.get("reviewCount"))
    rating = _positive_rating(agg.get("ratingValue")) if (review_count is None or review_count > 0) else None
    brand_obj = ld_obj.get("brand")
    brand = (
        R.flatten_text(brand_obj.get("name")) if isinstance(brand_obj, Mapping) else R.flatten_text(props.get("Бренд"))
    )
    country_obj = ld_obj.get("countryOfOrigin")
    country = R.flatten_text(country_obj.get("name")) if isinstance(country_obj, Mapping) else None

    canonical = offer_url or page_link(str(payload.get("url") or ""), SITE_BASE, ALLOWED_HOSTS) or build_card_url(sku)
    card = AptekaCardResponse(
        status="success",
        product_id=sku,
        title=title,
        dosage=R.flatten_text(props.get("Дозировка")),
        release_form=R.flatten_text(props.get("Форма выпуска")),
        pack_count=R.coerce_int(props.get("В упаковке")),
        active_substance=R.flatten_text(props.get("Действующее вещество")),
        brand=brand,
        manufacturer=R.flatten_text(attrs.get("Производитель")) or brand,
        country=country,
        price_rub=price_rub,
        old_price_rub=old_price_rub,
        in_stock=in_stock,
        rating=rating,
        review_count=review_count,
        url=canonical,
        image_url=_https_url_or_none(ld_obj.get("image")),
        reviews=_parse_ld_reviews(ld_obj.get("review")),
    )
    return card, warnings


# END_BLOCK_WALL_AND_NORMALIZERS
