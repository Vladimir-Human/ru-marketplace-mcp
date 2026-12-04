"""Pure DOM extractors, URL/ID validation and tile/card parsing for OnlineTrade.ru.

Zero network or browser I/O lives in this module. All JavaScript extractors
splice ``mcp_core.dom.JS_HELPERS`` and perform NO arithmetic in the browser:
they return raw display strings and let Python's ``prices_from_tile``,
``coerce_price``, ``coerce_int`` and ``coerce_rating`` enforce ``R-NO-FABRICATION``.

Live observations captured 2026-12-04 (www.onlinetrade.ru):
  * OnlineTrade serves ``<meta charset="windows-1251">`` and decodes
    ``/sitesearch.html?query=...`` in Windows-1251 (cp1251). Sending UTF-8
    Cyrillic produces mojibake and zero items.
  * Product URLs end in ``-<digits>.html`` where ``<digits>`` is the public
    ``Код товара`` (e.g. ``3954067``). Navigating ``/catalogue/p-<id>.html``
    redirects directly to the canonical product card URL.
  * Both search tiles (``.indexGoods__item__bonuses``) and card buy blocks
    (``.ic__hasSet__onbonus``) show ``ON-бонусов: 347 ₽`` with the amount in a
    child ``<span>`` carrying no bonus word of its own — those subtrees must be
    stripped before calling ``priceTextsIn``.
  * Product cards embed accessory recommendation tiles (``#tabs_accessories``,
    ``.indexGoods__item``) with lower prices and their own ``Купить`` buttons;
    card price and availability extraction stays strictly scoped to the product's
    own ``[itemprop="offers"]`` / ``.productPage__offer`` block.
  * Club/conditional prices (``Клубная цена`` / ``[class*="club"]``) are never
    mixed into regular everyday ``price_rub``; they are extracted separately into
    ``club_price_rub``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Pure URL/SKU validation, cp1251 query encoding, DOM extractor JS and Python normalization for OnlineTrade.ru.
# SCOPE: Pure parsing and extractor source generation; no browser, HTTP, cache or filesystem I/O.
# DEPENDS: mcp_core.dom, mcp_core.kit, mcp_core.resilience; models_output; stdlib re,typing,urllib.parse.
# LINKS: M-ONLINETRADE; M-DOM; M-KIT; M-RESILIENCE; R-ONLINETRADE-CONNECTOR; R-NO-FABRICATION; R-INPUT-TRUST; R-COMPARE-CONDITIONAL-PRICE.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# extract_product_id: Validate bare numeric SKU codes or host-checked onlinetrade.ru /catalogue/...-<id>.html URLs.
# encode_search_query: Percent-encode search queries in Windows-1251 as /sitesearch.html expects.
# build_search_url: Build canonical /sitesearch.html URL with cp1251 query.
# build_card_url: Rebuild safe canonical /catalogue/p-<id>.html navigation URL from validated digits only.
# SEARCH_EXTRACT_JS: Shared-helper JS extractor for OnlineTrade search grids and ServicePipe wall markers.
# CARD_EXTRACT_JS: Scoped buy-block JS extractor for OnlineTrade product cards, excluding bonus/club/recommendation traps.
# is_servicepipe_wall: Detect positive ServicePipe /xpvnsulc/ or JS-loader wall evidence without false positives.
# is_card_not_found: Detect explicit 404 card pages (JS flag or 404 H1/title with no price/stock).
# parse_rating_text: Parse star rating strings (0..5) via coerce_rating, refusing counts and out-of-range values.
# parse_mpn: Normalize manufacturer part number text or return None.
# tile_prices: Separate regular, old and conditional club prices using prices_from_tile and coerce_price.
# search_item_from_tile: Map one extracted search tile onto OnlinetradeSearchItemOut.
# card_from_payload: Map one extracted card payload onto OnlinetradeCardResponse plus validation warnings.
# END_MODULE_MAP

from __future__ import annotations

import re
import urllib.parse
from typing import Any

from mcp_core import resilience as R
from mcp_core.dom import JS_HELPERS, prices_from_tile, title_from_tile
from mcp_core.kit import host_checked_id, on_bot_check_page, page_link

from onlinetrade_connector.models_output import OnlinetradeCardResponse, OnlinetradeSearchItemOut

# START_BLOCK_HOSTS_AND_URLS
ALLOWED_HOSTS: tuple[str, ...] = ("www.onlinetrade.ru", "onlinetrade.ru")
IMAGE_HOSTS: tuple[str, ...] = ("static.onlinetrade.ru", "www.onlinetrade.ru", "onlinetrade.ru")
SITE_BASE = "https://www.onlinetrade.ru"
SEARCH_URL = f"{SITE_BASE}/sitesearch.html"
HOME_URL = f"{SITE_BASE}/"

# Product IDs on OnlineTrade are positive decimal integers (observed live:
# 7 digits, e.g. 3954067; accept 4..12 digits with no leading zero). Rejecting
# dot segments prevents path traversal (e.g. /catalogue/../../member/...).
_ID_DIGITS = r"[1-9]\d{3,11}"
_SAFE_SEG = r"(?!\.{1,2}(?:/|$))[A-Za-z0-9._-]+"
_PRODUCT_ID_RE = re.compile(rf"^/catalogue/(?:{_SAFE_SEG}/){{0,4}}{_SAFE_SEG}-({_ID_DIGITS})\.html$", re.I)
_BARE_ID_RE = re.compile(rf"{_ID_DIGITS}")
_RATING_HEAD_RE = re.compile(r"^\s*(\d(?:[.,]\d{1,2})?)\s+(?:звезд\w*|из\s*5)\b", re.I)
_STARS_CLASS_RE = re.compile(r"\bstars(\d)(?:_(\d))?\b", re.I)


# START_CONTRACT: extract_product_id
# PURPOSE: Extract a validated positive numeric OnlineTrade SKU code from a bare id or allowed-host product URL.
# INPUTS: Caller-supplied raw string (bare digits or URL/path).
# OUTPUTS: Validated positive digit string (4..12 digits, no leading zero), or None on malformed/off-host/traversal input.
# SIDE_EFFECTS: None.
# END_CONTRACT: extract_product_id
def extract_product_id(raw: str) -> str | None:
    """Pull the numeric product code out of an onlinetrade.ru URL or bare SKU."""
    if not isinstance(raw, str) or ".." in raw or "%2e" in raw.lower():
        return None
    candidate = host_checked_id(raw, hosts=ALLOWED_HOSTS, path_re=_PRODUCT_ID_RE, bare_re=_BARE_ID_RE)
    if candidate is None or not _BARE_ID_RE.fullmatch(candidate):
        return None
    return candidate


def encode_search_query(query: str) -> str:
    """Encode search query text as Windows-1251 for ``/sitesearch.html``."""
    cleaned = query.strip()
    cp_bytes = cleaned.encode("cp1251", errors="ignore")
    if cp_bytes.strip():
        return urllib.parse.quote_plus(cp_bytes)
    return urllib.parse.quote_plus(cleaned, encoding="utf-8")


def build_search_url(query: str) -> str:
    """Build the OnlineTrade search URL with Windows-1251 query encoding."""
    return f"{SEARCH_URL}?query={encode_search_query(query)}"


def build_card_url(product_id: str) -> str:
    """Rebuild the canonical safe navigation URL from validated numeric digits only."""
    return f"{SITE_BASE}/catalogue/p-{product_id}.html"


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
    const servicepipeWall = pathname.startsWith('/xpvnsulc/')
        || /разверните картинку правильно/i.test(h1Text)
        || docs.some(doc => !!doc.querySelector(
            'script[src*="servicepipe.tech"], script[src*="sp_rotated_captcha"], '
            + '#id_spinner, js-challenge-loader, #id_captcha_frame_div, #captcha-holder, #captcha_root'
        ));

    const ID_RE = /\\/catalogue\\/[^?#]+-([1-9]\\d{3,11})\\.html(?:$|[?#])/i;
    const DROP_PRICE_NOISE = [
        '.indexGoods__item__bonuses',
        '.ic__hasSet__onbonus',
        '[class*="onbonus"]',
        '[class*="bonus"]',
        '[class*="club"]',
        '[class*="Club"]',
        '.indexGoods__item__storeCode',
        '.indexGoods__item__stars',
        '.marks',
        '.mark',
        '.indexGoods__item__oldPrice',
        '[class*="oldPrice"]',
        '.price.old',
        's',
        '[class*="credit"]',
        '[class*="yaSplit"]',
    ];

    const tiles = [];
    const seenTile = new Set();
    for (const doc of docs) {
        for (const t of doc.querySelectorAll('.goods__items .indexGoods__item, .indexGoods__item')) {
            if (t.closest && t.closest('#tabs_accessories')) continue;
            if (!seenTile.has(t)) { seenTile.add(t); tiles.push(t); }
        }
    }
    if (!tiles.length) {
        for (const doc of docs) {
            for (const a of doc.querySelectorAll('a[href*="/catalogue/"]')) {
                const href = a.getAttribute('href') || a.href || '';
                if (!ID_RE.test(href) || href.includes('#tabs_feedbacks')) continue;
                const root = tileRootFor(a, ID_RE);
                if (root && !seenTile.has(root)) { seenTile.add(root); tiles.push(root); }
            }
        }
    }

    const out = [];
    const seenId = new Set();
    for (const tile of tiles) {
        let nameEl = tile.querySelector('a.indexGoods__item__name');
        if (!nameEl) {
            for (const cand of tile.querySelectorAll('a[href*="/catalogue/"]')) {
                const rawHref = cand.getAttribute('href') || '';
                if (!ID_RE.test(rawHref) || rawHref.includes('#tabs_feedbacks')) continue;
                if (cleanText(cand)) { nameEl = cand; break; }
            }
        }
        const anyLink = nameEl || tile.querySelector('a[href*="/catalogue/"]');
        if (!anyLink) continue;
        const href = anyLink.href || anyLink.getAttribute('href') || '';
        const m = href.match(ID_RE);
        if (!m || seenId.has(m[1])) continue;
        seenId.add(m[1]);

        const title = cleanText(nameEl)
            || (nameEl && nameEl.getAttribute('title'))
            || (anyLink.getAttribute('title') || '').replace(/^Подробнее о\\s*[«"]?|[»"]?$/g, '').trim()
            || null;

        const priceBlock = tile.querySelector('.indexGoods__item__price');
        const clubEl = tile.querySelector(
            '[class*="clubPrice"], [class*="club_price"], .price.club, .price.clubPrice'
        );
        const regularEl = priceBlock
            ? priceBlock.querySelector('.price.regular, .price:not([class*="club"]):not([class*="Club"]):not([class*="old"])')
            : null;
        const oldEl = tile.querySelector(
            '.indexGoods__item__oldPrice, [class*="oldPrice"], .price.old, s'
        );

        const priceScope = (priceBlock || tile).cloneNode(true);
        for (const sel of DROP_PRICE_NOISE) {
            for (const node of priceScope.querySelectorAll(sel)) node.remove();
        }
        const candidates = priceTextsIn(priceScope);

        let mpn = null;
        for (const line of tile.querySelectorAll('.indexGoods__item__storeCode__line')) {
            const txt = cleanText(line) || '';
            const mm = txt.match(/Код производителя:\\s*(.+)$/i);
            if (mm && mm[1]) { mpn = mm[1].trim(); break; }
        }

        const starsEl = tile.querySelector('.indexGoods__item__stars .starsSVG, .starsSVG');
        const ratingText = starsEl
            ? (starsEl.getAttribute('title') || starsEl.className || null)
            : null;
        const starsLink = tile.querySelector('.indexGoods__item__stars a');
        const reviewCountText = starsLink ? cleanTextWithout(starsLink, ['.starsSVG']) : null;

        const manageEl = tile.querySelector('.indexGoods__item__manage');
        const manageText = cleanText(manageEl) || '';
        const buyBtn = manageEl
            ? manageEl.querySelector('a[data-handler="buy"], button[data-handler="buy"], .button__orange')
            : null;
        let available = null;
        if (/нет в наличии|снят с продажи|ожидается|сообщить о поступлении|под заказ|закончил/i.test(manageText)) {
            available = false;
        } else if (buyBtn || /купить|в корзину/i.test(manageText)) {
            available = true;
        }

        const imgEl = tile.querySelector('.indexGoods__item__image img, img');
        const imgUrl = imgEl ? (imgEl.getAttribute('src') || null) : null;

        out.push({
            product_id: m[1],
            title: title,
            price_meta: null,
            price_text: regularEl && !(clubEl && clubEl.contains(regularEl)) ? cleanText(regularEl) : null,
            old_price_text: cleanText(oldEl),
            old_price_marked: true,
            club_price_text: clubEl ? cleanTextWithout(clubEl, ['.ic__hasSet__onbonus', '[class*="bonus"]']) : null,
            price_texts: candidates,
            mpn: mpn,
            rating_text: ratingText,
            review_count_text: reviewCountText,
            is_available: available,
            url: href.split('#')[0],
            image_url: imgUrl,
        });
        if (out.length >= 48) break;
    }

    const emptyEl = document.querySelector('#js__usualStringBlock__ID, .js__usualStringBlock');
    const searchScopeText = cleanText(document.querySelector('.pageSearch, #main_area')) || '';
    const emptyNotice = !out.length && !servicepipeWall && (
        !!emptyEl || /ничего не найдено|таких товаров не нашлось/i.test(searchScopeText)
    );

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
    const rawH1 = document.querySelector('#goods_content h1[itemprop="name"], #goods_content h1, h1[itemprop="name"], h1');
    const h1Text = cleanText(rawH1) || '';
    const servicepipeWall = pathname.startsWith('/xpvnsulc/')
        || /разверните картинку правильно/i.test(h1Text)
        || !!document.querySelector(
            'script[src*="servicepipe.tech"], script[src*="sp_rotated_captcha"], '
            + '#id_spinner, js-challenge-loader, #id_captcha_frame_div, #captcha-holder, #captcha_root'
        );

    const railSel = '#tabs_accessories, .miniHorizontalTiles, .indexGoods__item, [class*="recommend"], [class*="Recommend"], aside';
    const inRail = (el) => {
        for (let n = el; n; n = n.parentElement) {
            if (n.matches && n.matches(railSel)) return true;
        }
        return false;
    };

    const rawTitle = rawH1 && !inRail(rawH1) && !servicepipeWall ? cleanText(rawH1) : null;

    const rawBuyBlock = document.querySelector(
        '#goods_content [itemprop="offers"], #goods_content .productPage__offer, .productPage__offer, [itemprop="offers"]'
    );
    const buyBlock = rawBuyBlock && !inRail(rawBuyBlock) ? rawBuyBlock : null;

    const clubEl = buyBlock
        ? buyBlock.querySelector('[class*="clubPrice"], [class*="club_price"], .price.club, .price.clubPrice')
        : null;
    const actualWrap = buyBlock
        ? buyBlock.querySelector('.catalog__displayedItem__actualPrice, .js__actualPrice')
        : null;
    const metaPriceEl = actualWrap
        ? actualWrap.querySelector('[itemprop="price"][content]')
        : (buyBlock ? buyBlock.querySelector('[itemprop="price"][content]') : null);
    const priceMeta = metaPriceEl && !(clubEl && clubEl.contains(metaPriceEl))
        ? metaPriceEl.getAttribute('content')
        : null;

    const priceText = actualWrap && !(clubEl && clubEl.contains(actualWrap))
        ? cleanTextWithout(actualWrap, ['[class*="club"]', '[class*="Club"]', '[class*="old"]'])
        : null;
    const oldPriceEl = buyBlock
        ? buyBlock.querySelector('.catalog__displayedItem__oldPrice, s[class*="oldPrice"], .price.old')
        : null;
    const oldPriceText = cleanText(oldPriceEl);
    const clubPriceText = clubEl ? cleanTextWithout(clubEl, ['.ic__hasSet__onbonus', '[class*="bonus"]']) : null;

    let priceTexts = {attached: [], other: []};
    if (buyBlock) {
        const cleanBuy = buyBlock.cloneNode(true);
        const dropSels = [
            '.ic__hasSet__onbonus',
            '[class*="onbonus"]',
            '[class*="bonus"]',
            '[class*="club"]',
            '[class*="Club"]',
            '.mark',
            '.marks',
            '.catalog__displayedItem__oldPrice',
            '[class*="oldPrice"]',
            '.price.old',
            's',
            '#productPage__yaSplit_Link',
            '[class*="yaSplit"]',
            '[class*="credit"]',
            '.catalog__displayedItem__numsToBuy',
            '.productPage__offerInfo',
        ];
        for (const sel of dropSels) {
            for (const node of cleanBuy.querySelectorAll(sel)) node.remove();
        }
        priceTexts = priceTextsIn(cleanBuy);
    }

    let available = null;
    const availLink = buyBlock ? buyBlock.querySelector('link[itemprop="availability"], meta[itemprop="availability"]') : null;
    const availHref = availLink ? (availLink.getAttribute('href') || availLink.getAttribute('content') || '') : '';
    const buyBtn = buyBlock
        ? buyBlock.querySelector('a[data-handler="buy"], button[data-handler="buy"], .catalog__displayedItem__button .button__orange')
        : null;
    const buyText = buyBlock ? (cleanTextWithout(buyBlock, ['.ic__hasSet__onbonus', '[class*="yaSplit"]']) || '') : '';
    const mainRoot = document.querySelector('#goods_content') || document.body;
    const mainText = mainRoot ? (cleanTextWithout(mainRoot, ['script', 'style', railSel, '#tabs_feedbacks']) || '') : '';

    if (/OutOfStock|Discontinued|SoldOut|PreOrder/i.test(availHref)) {
        available = false;
    } else if (buyBlock && /нет в наличии|снят с продажи|товар закончился|ожидается|под заказ|сообщить о поступлении/i.test(buyText)) {
        available = false;
    } else if (/InStock/i.test(availHref)) {
        available = true;
    } else if (buyBlock && (buyBtn || /в наличии|купить|в корзину/i.test(buyText))) {
        available = true;
    } else if (/нет в наличии|снят с продажи|товар закончился|ожидается/i.test(mainText)) {
        available = false;
    }

    let productId = null;
    const storeCodeEl = document.querySelector('#goods_content .catalog__displayedItem__storeCode, .catalog__displayedItem__storeCode');
    if (storeCodeEl && !inRail(storeCodeEl)) {
        const cm = (cleanText(storeCodeEl) || '').match(/Код товара:\\s*([1-9]\\d{3,11})/i);
        if (cm) productId = cm[1];
    }
    const canonicalEl = document.querySelector('link[rel="canonical"]');
    const canonicalUrl = (canonicalEl && canonicalEl.getAttribute('href')) || (location && location.href) || '';
    if (!productId) {
        const um = canonicalUrl.match(/-([1-9]\\d{3,11})\\.html(?:$|[?#])/i);
        if (um) productId = um[1];
    }

    let mpn = null;
    const skuMeta = buyBlock ? buyBlock.querySelector('meta[itemprop="sku"]') : null;
    if (skuMeta) mpn = (skuMeta.getAttribute('content') || '').trim() || null;
    if (!mpn) {
        for (const line of document.querySelectorAll('.descr__techicalBrand__line')) {
            if (inRail(line)) continue;
            const mm = (cleanText(line) || '').match(/Код производителя:\\s*(.+)$/i);
            if (mm && mm[1]) { mpn = mm[1].trim(); break; }
        }
    }

    const aggRoot = document.querySelector('#goods_content [itemprop="aggregateRating"], [itemprop="aggregateRating"]');
    const ratingMeta = aggRoot && !inRail(aggRoot) ? aggRoot.querySelector('meta[itemprop="ratingValue"]') : null;
    const countMeta = aggRoot && !inRail(aggRoot) ? aggRoot.querySelector('meta[itemprop="ratingCount"]') : null;
    const ratingText = ratingMeta ? (ratingMeta.getAttribute('content') || null) : null;
    const reviewCountText = countMeta ? (countMeta.getAttribute('content') || null) : null;

    const notFoundRe = /страница не найдена|товар не найден|ошибка 404/i;
    const notFound = !servicepipeWall && !buyBlock && (
        notFoundRe.test(h1Text)
        || notFoundRe.test(document.title || '')
        || notFoundRe.test(mainText)
    );
    const title = notFound ? null : rawTitle;

    return JSON.stringify({
        product_id: productId,
        title: title,
        price_meta: priceMeta,
        price_text: priceText,
        old_price_text: oldPriceText,
        old_price_marked: true,
        club_price_text: clubPriceText,
        price_texts: priceTexts,
        mpn: mpn,
        rating_text: ratingText,
        review_count_text: reviewCountText,
        is_available: available,
        canonical_url: canonicalUrl,
        page_url: (location && location.href) || '',
        page_title: document.title || '',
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
    if on_bot_check_page(data.get("page_url")):
        return True
    title_key = "page_title" if "page_title" in data else "title"
    title = str(data.get(title_key) or "").lower()
    return "доступ ограничен" in title or "servicepipe" in title


_NOT_FOUND_RE = re.compile(r"страница не найдена|товар не найден|ошибка 404", re.IGNORECASE)


def is_card_not_found(payload: dict[str, Any]) -> bool:
    """Detect explicit 404 / not-found card pages, including 404 H1/title fallbacks."""
    if payload.get("not_found") is True:
        return True
    price, _old, club_price = tile_prices(payload)
    avail = payload.get("is_available")
    is_available = avail if isinstance(avail, bool) else None
    if price is None and club_price is None and is_available is None:
        for key in ("title", "page_title"):
            value = payload.get(key)
            if isinstance(value, str) and _NOT_FOUND_RE.search(value):
                return True
    return False


def parse_rating_text(raw: Any) -> float | None:
    """Parse an OnlineTrade star rating (``"5.0"``, ``"5 звезд по 7 оценкам"``, ``"starsSVG stars5"``)."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        if cls_match := _STARS_CLASS_RE.search(text):
            whole, frac = cls_match.group(1), cls_match.group(2)
            candidate = f"{whole}.{frac}" if frac else whole
            return R.coerce_rating(candidate)
        direct = R.coerce_rating(text)
        if direct is not None:
            return direct
        if head := _RATING_HEAD_RE.match(text):
            return R.coerce_rating(head.group(1))
        return None
    return R.coerce_rating(raw)


def parse_mpn(raw: Any) -> str | None:
    """Return a clean non-empty manufacturer part number, or None."""
    text = R.flatten_text(raw)
    if not text or len(text) > 120:
        return None
    return text


def _normalize_image_url(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    link = page_link(raw, "https://static.onlinetrade.ru", IMAGE_HOSTS)
    return link or None


# START_CONTRACT: tile_prices
# PURPOSE: Separate regular everyday price, strikethrough old price and conditional club price without fabrication.
# INPUTS: Extracted search tile or card payload mapping.
# OUTPUTS: (price_rub, old_price_rub, club_price_rub), each float > 0 or None (never 0).
# SIDE_EFFECTS: None.
# END_CONTRACT: tile_prices
def tile_prices(tile: dict[str, Any]) -> tuple[float | None, float | None, float | None]:
    """Return ``(price_rub, old_price_rub, club_price_rub)`` for one tile or card.

    Club price is parsed strictly from ``club_price_text`` / ``club_price_rub``
    and NEVER promoted into ``price_rub`` (R-NO-FABRICATION,
    R-COMPARE-CONDITIONAL-PRICE).
    """
    price, old_price = prices_from_tile(tile)
    club_price = R.coerce_price(tile.get("club_price_text"))
    if club_price is None:
        club_price = R.coerce_price(tile.get("club_price_rub"))
    return price, old_price, club_price


def search_item_from_tile(tile: dict[str, Any]) -> OnlinetradeSearchItemOut:
    """Map one extracted search tile onto the public wire model."""
    price, old_price, club_price = tile_prices(tile)
    raw_url = tile.get("url")
    norm_url = (
        page_link(raw_url, SITE_BASE, ALLOWED_HOSTS)
        if isinstance(raw_url, str) and raw_url.strip()
        else ("" if raw_url == "" else None)
    )
    raw_pid = tile.get("product_id")
    pid = str(raw_pid).strip() if isinstance(raw_pid, (str, int)) and not isinstance(raw_pid, bool) else None
    if pid and not pid.isdigit():
        pid = extract_product_id(pid)
    avail = tile.get("is_available")
    is_available = avail if isinstance(avail, bool) else None
    return OnlinetradeSearchItemOut(
        product_id=pid or None,
        title=title_from_tile(tile),
        price_rub=price,
        old_price_rub=old_price,
        club_price_rub=club_price,
        mpn=parse_mpn(tile.get("mpn")),
        rating=parse_rating_text(tile.get("rating_text")),
        review_count=R.coerce_int(tile.get("review_count_text")),
        is_available=is_available,
        url=norm_url,
        image_url=_normalize_image_url(tile.get("image_url")),
    )


def card_from_payload(
    payload: dict[str, Any],
    *,
    requested_id: str,
    fallback_url: str,
    tier: str,
) -> tuple[OnlinetradeCardResponse, list[str]]:
    """Map one extracted card payload onto ``OnlinetradeCardResponse`` plus warnings."""
    title = title_from_tile(payload)
    price, old_price, club_price = tile_prices(payload)
    avail = payload.get("is_available")
    is_available = avail if isinstance(avail, bool) else None

    canonical = page_link(payload.get("canonical_url"), SITE_BASE, ALLOWED_HOSTS)
    if not canonical:
        canonical = page_link(payload.get("page_url"), SITE_BASE, ALLOWED_HOSTS) or fallback_url

    extracted_pid = payload.get("product_id")
    pid = (
        str(extracted_pid).strip()
        if isinstance(extracted_pid, (str, int))
        and not isinstance(extracted_pid, bool)
        and str(extracted_pid).strip().isdigit()
        else requested_id
    )

    warnings: list[str] = []
    if is_available is not False and price is None:
        if club_price is not None:
            warnings.append(
                "club_price_only: card shows only a conditional club price without an everyday regular price; "
                "price_rub kept null"
            )
        elif is_available is True:
            warnings.append(
                "in_stock_no_price: card is available but no regular price block matched — "
                "the buy-block layout may have moved; verify manually"
            )
        else:
            warnings.append(
                "no_card_price: card has no readable regular price and availability could not be verified — "
                "the buy-block layout may have moved; verify manually"
            )

    result = OnlinetradeCardResponse(
        product_id=pid,
        title=title,
        price_rub=price,
        old_price_rub=old_price,
        club_price_rub=club_price,
        mpn=parse_mpn(payload.get("mpn")),
        rating=parse_rating_text(payload.get("rating_text")),
        review_count=R.coerce_int(payload.get("review_count_text")),
        is_available=is_available,
        url=canonical,
        tier_used=tier,
    )
    return result, warnings


# END_BLOCK_PURE_NORMALIZATION
