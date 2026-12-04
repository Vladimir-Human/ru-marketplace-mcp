"""Pure EApteka (eapteka.ru) SSR HTML parser and input validator.

Every function here is pure: no network, no asyncio, no FastMCP, no disk I/O.
Key upstream behaviours encoded here (verified live 2026-12-04):
  1. **Nav bestseller decoy trap:** EApteka embeds ``.bestsellers--item`` cards
     inside the global navigation menu on EVERY page (including empty searches).
     Search parsing reads strictly ``<article class="listing-card ...">`` inside
     ``<div class="listing cc-group" ...>`` and ignores nav bestsellers.
  2. **Price-role separation:** everyday retail price populates ``price_rub``
     (``None`` when missing/0/OOS — never ``0``); conditional loyalty/personal
     prices inside ``.offer-tools__personal-price-wrap`` stay separate in
     ``personal_price_rub``; struck old prices populate ``old_price_rub`` only
     when strictly greater than ``price_rub``.
  3. **Unrated zero trap:** EApteka emits ``{"itemRating":0,"itemCount":0}`` on
     unrated cards — rating MUST become ``None``, never ``0.0``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Parse EApteka SSR search listings and product cards purely from UTF-8 HTML and validate goods IDs/URLs.
# SCOPE: Scoped HTML extraction, nav decoy exclusion, everyday vs personal price separation, strict host checks.
# DEPENDS: mcp_core.kit, mcp_core.resilience; eapteka_connector.models_output; stdlib html,json,math,re,typing,urllib.parse.
# LINKS: M-EAPTEKA-PARSER; M-EAPTEKA; M-KIT; M-RESILIENCE; R-NO-FABRICATION; R-NO-PERSONAL-DATA; R-NAV-HOSTS.invariant.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# parse_goods_input: Validate positive numeric EApteka goods id, id<digits>, or host-checked /goods/id<digits>/ URL.
# looks_like_wall_html: Detect anti-bot challenge pages lacking EApteka catalog markers.
# parse_title_pharmacy_facts: Extract explicit dosage, release form and pack count from title without guessing.
# parse_search_html: Extract scoped listing-card articles, total count and pagination while rejecting nav decoys.
# parse_card_html: Extract scoped product card catalog facts, everyday/personal/old prices and ratings.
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
from mcp_core.kit import page_link, url_on_hosts

from eapteka_connector.models_output import EaptekaCardResponse, EaptekaSearchItemOut

SITE_BASE = "https://www.eapteka.ru"
DEFAULT_ALLOWED_HOSTS: tuple[str, ...] = ("www.eapteka.ru", "eapteka.ru")

_POSITIVE_ID_RE = re.compile(r"^[1-9]\d{0,11}$")
_ID_PREFIX_RE = re.compile(r"^id([1-9]\d{0,11})$", re.IGNORECASE)
_GOODS_PATH_RE = re.compile(r"^/goods/id([1-9]\d{0,11})/?$", re.IGNORECASE)

_LISTING_OPEN_RE = re.compile(r'<div\b[^>]*class="[^"]*\blisting\s+cc-group\b[^"]*"[^>]*>', re.IGNORECASE)
_DATA_TOTAL_RE = re.compile(r'\bdata-total="(\d+)"', re.IGNORECASE)
_ARTICLE_OPEN_RE = re.compile(r'<article\b[^>]*class="[^"]*\blisting-card\b[^"]*"[^>]*>', re.IGNORECASE)
_ARTICLE_CLOSE_RE = re.compile(r"</article>", re.IGNORECASE)
_DIV_TAG_RE = re.compile(r"<div\b|</div>", re.IGNORECASE)
_OLDMA_OFFER_RE = re.compile(r"""data-oldma-offer='(\{[^']+\})'""", re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_PAGEN_RE = re.compile(r"PAGEN_1=(\d+)", re.IGNORECASE)

_DOSAGE_RE = re.compile(
    r"(?<![A-Za-zА-Яа-яЁё0-9])\d+(?:[.,]\d+)?\s*(?:мг|г|мкг|мл|%|ме)"
    r"(?:\s*\+\s*\d+(?:[.,]\d+)?\s*(?:мг|г|мкг|мл|%|ме))*"
    r"(?=$|[\s,.;:)/\]])",
    re.IGNORECASE,
)
_PACK_COUNT_RE = re.compile(
    r"(?:№|N)\s*([1-9]\d{0,3})\b|\b([1-9]\d{0,3})\s*(?:шт|таб|капс|фл|амп|пак|саше)\.?(?=\s|$|[,;.)])",
    re.IGNORECASE,
)
_RELEASE_FORM_RE = re.compile(
    r"\b(таблетки|капсулы|гель|мазь|раствор|суспензия|сироп|спрей|капли|свечи|суппозитории|порошок|крем|ампулы|пастилки|гранулы)\b",
    re.IGNORECASE,
)

_WALL_MARKERS: tuple[str, ...] = (
    "ddos-guard",
    "qrator",
    "checking your browser",
    "проверка браузера",
    "доступ ограничен",
    "access denied",
    "smartcaptcha",
)


# START_BLOCK_INPUT_VALIDATION
def parse_goods_input(
    raw: str,
    *,
    allowed_hosts: tuple[str, ...] = DEFAULT_ALLOWED_HOSTS,
) -> str | None:
    """Validate a numeric EApteka goods id, ``id<num>``, or host-checked ``/goods/id<num>/`` URL."""
    text = (raw or "").strip()
    if (
        not text
        or "\\" in text
        or ".." in text
        or "%2e" in text.lower()
        or any(ord(c) < 0x20 or ord(c) == 0x7F for c in text)
    ):
        return None
    if _POSITIVE_ID_RE.fullmatch(text):
        return text
    pref = _ID_PREFIX_RE.fullmatch(text)
    if pref:
        return pref.group(1)
    if not url_on_hosts(text, allowed_hosts, allow_schemeless=True):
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
    match = _GOODS_PATH_RE.fullmatch(parts.path)
    return match.group(1) if match else None


def looks_like_wall_html(body: str) -> bool:
    """Return True when HTML lacks EApteka catalog markers and matches WAF wall markers."""
    if _LISTING_OPEN_RE.search(body) or "offer-card__tools" in body or "sec-item-alt" in body:
        return False
    head = body.lstrip()[:4000].lower()
    return any(marker in head for marker in _WALL_MARKERS)


# END_BLOCK_INPUT_VALIDATION


# START_BLOCK_HTML_HELPERS
def _clean_text(fragment: str | None) -> str | None:
    if not fragment:
        return None
    text = html_lib.unescape(_TAG_RE.sub(" ", fragment))
    collapsed = _WS_RE.sub(" ", text).strip()
    return collapsed or None


def _https_url_or_none(raw: Any) -> str | None:
    text = R.flatten_text(raw)
    if not text:
        return None
    try:
        parts = urllib.parse.urlsplit(text)
    except ValueError:
        return None
    return text if parts.scheme == "https" and bool(parts.hostname) else None


def parse_title_pharmacy_facts(title: str) -> tuple[str | None, str | None, int | None]:
    """Extract explicit dosage, release form and pack count from a product title without guessing."""
    clean = R.flatten_text(title) or ""
    dose_m = _DOSAGE_RE.search(clean)
    form_m = _RELEASE_FORM_RE.search(clean)
    pack_m = _PACK_COUNT_RE.search(clean)
    dosage = dose_m.group(0).strip() if dose_m else None
    release_form = form_m.group(1).lower() if form_m else None
    pack_raw = (pack_m.group(1) or pack_m.group(2)) if pack_m else None
    pack_count = R.coerce_int(pack_raw) if pack_raw else None
    return dosage, release_form, pack_count


def _parse_prescription(raw_type: Any, dispensing_text: str | None = None) -> bool | None:
    norm = (R.flatten_text(raw_type) or "").lower()
    if norm == "no_recipe":
        return False
    if norm in ("recipe", "strict_recipe", "pku"):
        return True
    if dispensing_text:
        low = dispensing_text.lower()
        if "без рецепта" in low:
            return False
        if "по рецепту" in low:
            return True
    return None


def _extract_oldma_offer(fragment: str) -> Mapping[str, Any]:
    for match in _OLDMA_OFFER_RE.finditer(fragment):
        try:
            obj = json.loads(html_lib.unescape(match.group(1)))
        except json.JSONDecodeError:
            continue
        if isinstance(obj, Mapping) and obj.get("itemId") is not None:
            return obj
    return {}


def _positive_rating(raw: Any, *, review_count: int | None) -> float | None:
    if review_count is not None and review_count <= 0:
        return None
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


def _slice_balanced_div(html: str, start: int) -> tuple[str, int]:
    """Return ``(div_html, end_offset)`` for the balanced ``<div>...</div>`` starting at ``start``."""
    depth = 0
    for match in _DIV_TAG_RE.finditer(html, start):
        if match.group(0).lower().startswith("<div"):
            depth += 1
        else:
            depth -= 1
            if depth == 0:
                return html[start : match.end()], match.end()
    return html[start:], len(html)


def _extract_personal_price(scoped: str) -> float | None:
    """Extract conditional loyalty price inside a balanced ``offer-tools__personal-price-wrap`` div."""
    pers_open = re.search(r'<div\b[^>]*class="[^"]*\boffer-tools__personal-price-wrap\b[^"]*"[^>]*>', scoped, re.I)
    if not pers_open:
        return None
    pers_block, _ = _slice_balanced_div(scoped, pers_open.start())
    dp_m = re.search(r'\bdata-price="([^"]*)"', pers_block)
    if dp_m:
        parsed = R.coerce_price(dp_m.group(1))
        if parsed is not None:
            return parsed
    pers_text = _clean_text(pers_block) or ""
    cur_m = re.search(r"(\d{1,9}(?:[\s\xa0]\d{1,3}){0,4}(?:[.,]\d{1,4})?)\s*(?:₽|руб\.?)", pers_text, re.I)
    return R.coerce_price(cur_m.group(1)) if cur_m else None


def _extract_card_image(full_html: str, scoped: str) -> str | None:
    """Extract product card image URL from og:image, schema.org image meta, or gallery img."""
    for pat, source in (
        (r'<meta[^>]+(?:property="og:image"|itemprop="image")[^>]+content="([^"]+)"', full_html),
        (r'<meta[^>]+content="([^"]+)"[^>]+(?:property="og:image"|itemprop="image")', full_html),
        (r'<img[^>]+class="[^"]*(?:gallery|photo|offer-card__img)[^"]*"[^>]+src="([^"]+)"', scoped),
    ):
        match = re.search(pat, source, re.I)
        if match:
            url = _https_url_or_none(match.group(1))
            if url:
                return url
    return None


def _discount_percent(price: float | None, old_price: float | None) -> int | None:
    if price is None or old_price is None or old_price <= price or old_price <= 0:
        return None
    pct = round((1.0 - price / old_price) * 100)
    return pct if 1 <= pct <= 99 else None


# END_BLOCK_HTML_HELPERS


# START_BLOCK_SEARCH_AND_CARD_PARSERS
def _parse_search_article(article: str) -> EaptekaSearchItemOut | None:
    offer = _extract_oldma_offer(article)
    xml_id_m = re.search(r'\bdata-xml-id="([1-9]\d{0,11})"', article)
    raw_id = R.coerce_int(offer.get("itemId"))
    goods_id = str(raw_id) if (raw_id is not None and raw_id > 0) else (xml_id_m.group(1) if xml_id_m else "")
    if not goods_id:
        return None

    title_m = re.search(r'class="[^"]*listing-card__title-link[^"]*"[^>]*>(.*?)</a>', article, re.S)
    meta_name_m = re.search(r'<meta\s+itemprop="name"\s+content="([^"]+)"', article)
    title = (
        _clean_text(offer.get("itemName") if isinstance(offer.get("itemName"), str) else None)
        or _clean_text(title_m.group(1) if title_m else None)
        or _clean_text(meta_name_m.group(1) if meta_name_m else None)
    )
    if not title:
        return None

    in_stock: bool | None = None
    if isinstance(offer.get("itemStock"), bool):
        in_stock = offer["itemStock"]
    elif "schema.org/InStock" in article:
        in_stock = True
    elif "schema.org/OutOfStock" in article:
        in_stock = False

    price_attr_m = re.search(r'class="listing-card__price-new[^"]*"[^>]*data-price="([^"]*)"', article)
    meta_price_m = re.search(r'<meta\s+itemprop="price"\s+content="([^"]*)"', article)
    raw_price = (
        price_attr_m.group(1) if price_attr_m else (meta_price_m.group(1) if meta_price_m else offer.get("itemPrice"))
    )
    price_rub = R.coerce_price(raw_price) if in_stock is not False else None

    old_m = re.search(r'class="listing-card__price-old[^"]*"[^>]*>(.*?)</', article, re.S)
    raw_old = _clean_text(old_m.group(1)) if old_m else None
    old_price_rub = R.coerce_price(raw_old) if raw_old else None
    if old_price_rub is not None and (price_rub is None or old_price_rub <= price_rub):
        old_price_rub = None

    brand_m = re.search(r'<span class="listing-card__brand">.*?</span>\s*<a[^>]*>(.*?)</a>', article, re.S)
    manuf_m = re.search(r'<span class="listing-card__manufacturer">.*?</span>\s*<a[^>]*>(.*?)</a>', article, re.S)
    ing_m = re.search(r'<span class="listing-card__ingredient">.*?</span>\s*<a[^>]*>(.*?)</a>', article, re.S)
    img_m = re.search(r'<div class="listing-card__img[^>]*>.*?<img[^>]*\bsrc="([^"]+)"', article, re.S)

    dosage, release_form, pack_count = parse_title_pharmacy_facts(title)
    return EaptekaSearchItemOut(
        goods_id=goods_id,
        title=title,
        dosage=dosage,
        release_form=release_form,
        pack_count=pack_count,
        active_substance=_clean_text(ing_m.group(1)) if ing_m else None,
        brand=R.flatten_text(offer.get("itemBrand")) or (_clean_text(brand_m.group(1)) if brand_m else None),
        manufacturer=_clean_text(manuf_m.group(1)) if manuf_m else None,
        category=R.flatten_text(offer.get("itemCategory")),
        prescription_required=_parse_prescription(offer.get("itemPrescriptionType")),
        price_rub=price_rub,
        old_price_rub=old_price_rub,
        discount_percent=_discount_percent(price_rub, old_price_rub),
        in_stock=in_stock,
        delivery_type=R.flatten_text(offer.get("itemDeliveryType")),
        url=page_link(f"/goods/id{goods_id}/", SITE_BASE, DEFAULT_ALLOWED_HOSTS) or None,
        image_url=_https_url_or_none(img_m.group(1) if img_m else None),
    )


def parse_search_html(html: str, *, page: int = 1) -> tuple[list[EaptekaSearchItemOut], int | None, bool, list[str]]:
    """Parse EApteka search HTML strictly inside ``.listing.cc-group`` (excluding nav bestsellers)."""
    listing_m = _LISTING_OPEN_RE.search(html or "")
    if not listing_m:
        if "товар не найден" in (html or "").lower():
            return [], 0, False, []
        raise ValueError("EApteka search HTML is missing the .listing.cc-group container")

    total_m = _DATA_TOTAL_RE.search(listing_m.group(0))
    total = R.coerce_int(total_m.group(1)) if total_m else None

    # Slice strictly to the balanced .listing.cc-group <div>...</div> so earlier nav
    # .bestsellers--item decoys and trailing recommendation sections can never leak.
    listing_block, _listing_end = _slice_balanced_div(html, listing_m.start())
    items: list[EaptekaSearchItemOut] = []
    warnings: list[str] = []
    seen: set[str] = set()
    pos = 0
    while True:
        open_m = _ARTICLE_OPEN_RE.search(listing_block, pos)
        if not open_m:
            break
        close_m = _ARTICLE_CLOSE_RE.search(listing_block, open_m.end())
        if not close_m:
            break
        article = listing_block[open_m.start() : close_m.end()]
        pos = close_m.end()
        item = _parse_search_article(article)
        if item is None:
            warnings.append("search_item_skipped: unreadable listing-card article")
            continue
        if item.goods_id in seen:
            continue
        seen.add(item.goods_id)
        items.append(item)

    max_page_seen = max((int(p) for p in _PAGEN_RE.findall(html[listing_m.start() :])), default=1)
    has_next = max_page_seen > page
    return items, total, has_next, warnings


def parse_card_html(html: str, *, expected_id: str | None = None) -> tuple[EaptekaCardResponse, list[str]]:
    """Parse an EApteka product card page into ``EaptekaCardResponse``."""
    text = html or ""
    sec_idx = text.find("sec-item-alt")
    tools_idx = text.find("offer-card__tools")
    if sec_idx == -1 and tools_idx == -1:
        raise ValueError("EApteka card HTML is missing sec-item-alt / offer-card__tools")

    scoped = text[max(0, sec_idx) :] if sec_idx != -1 else text
    h1_m = re.search(r"<h1[^>]*>(.*?)</h1>", scoped, re.S)
    title = _clean_text(h1_m.group(1)) if h1_m else None
    offer = _extract_oldma_offer(scoped)
    if not title:
        title = _clean_text(offer.get("itemName") if isinstance(offer.get("itemName"), str) else None)
    art_m = re.search(r'data-action="article"[^>]*>(\d+)<', scoped)
    raw_id = R.coerce_int(offer.get("itemId"))
    goods_id = (
        str(raw_id) if (raw_id is not None and raw_id > 0) else (art_m.group(1) if art_m else (expected_id or ""))
    )
    if not title or not goods_id:
        raise ValueError("EApteka card HTML is missing title or goods_id")
    if expected_id is not None and goods_id != expected_id:
        raise ValueError(f"EApteka card goods_id mismatch: expected {expected_id}, got {goods_id}")

    warnings: list[str] = []
    in_stock: bool | None = None
    if isinstance(offer.get("itemStock"), bool):
        in_stock = offer["itemStock"]
    elif "schema.org/InStock" in scoped:
        in_stock = True
    elif "schema.org/OutOfStock" in scoped:
        in_stock = False

    price_m = re.search(r'class="offer-tools__price_num-strong"[^>]*data-price="([^"]*)"', scoped)
    meta_price_m = re.search(r'<meta\s+itemprop="price"\s+content="([^"]*)"', scoped)
    raw_price = price_m.group(1) if price_m else (meta_price_m.group(1) if meta_price_m else offer.get("itemPrice"))
    price_rub = R.coerce_price(raw_price) if in_stock is not False else None

    old_m = re.search(r'class="offer-tools__old-price"[^>]*>(.*?)</div>', scoped, re.S)
    raw_old = _clean_text(old_m.group(1)) if old_m else None
    old_price_rub = R.coerce_price(raw_old) if raw_old else None
    if old_price_rub is not None and (price_rub is None or old_price_rub <= price_rub):
        old_price_rub = None

    personal_price_rub = _extract_personal_price(scoped) if in_stock is not False else None

    if price_rub is None and in_stock is not False:
        warnings.append("no_price: EApteka card returned no readable everyday price")

    manuf_m = re.search(r"Производитель:\s*<a[^>]*>(.*?)</a>", scoped, re.S)
    ing_m = re.search(r"Действующее вещество:\s*<a[^>]*>(.*?)</a>", scoped, re.S)
    shelf_m = re.search(r"Срок годности:\s*<span[^>]*>(.*?)</span>", scoped, re.S)
    disp_m = re.search(
        r'Условия отпуска из аптек.{0,400}?<div class="offer-instruction__item-text">(.*?)</div>',
        scoped,
        re.S,
    )
    brand_meta_m = re.search(r'<meta\s+itemprop="brand"\s+content="([^"]+)"', scoped)
    rev_m = re.search(r"data-entity-reviews=[^>]*data-offer='(\{[^']+\})'", scoped, re.S)

    rating: float | None = None
    review_count: int | None = None
    if rev_m:
        try:
            rev_obj = json.loads(html_lib.unescape(rev_m.group(1)))
            if isinstance(rev_obj, Mapping):
                review_count = R.coerce_int(rev_obj.get("itemCount"))
                rating = _positive_rating(rev_obj.get("itemRating"), review_count=review_count)
        except json.JSONDecodeError:
            pass

    dosage, release_form, pack_count = parse_title_pharmacy_facts(title)
    card = EaptekaCardResponse(
        status="success",
        goods_id=goods_id,
        title=title,
        dosage=dosage,
        release_form=release_form,
        pack_count=pack_count,
        active_substance=_clean_text(ing_m.group(1)) if ing_m else None,
        brand=R.flatten_text(offer.get("itemBrand")) or (_clean_text(brand_meta_m.group(1)) if brand_meta_m else None),
        manufacturer=_clean_text(manuf_m.group(1)) if manuf_m else None,
        category=R.flatten_text(offer.get("itemCategory")),
        prescription_required=_parse_prescription(
            offer.get("itemPrescriptionType"), _clean_text(disp_m.group(1)) if disp_m else None
        ),
        shelf_life_label=_clean_text(shelf_m.group(1)) if shelf_m else None,
        price_rub=price_rub,
        personal_price_rub=personal_price_rub,
        old_price_rub=old_price_rub,
        discount_percent=_discount_percent(price_rub, old_price_rub),
        in_stock=in_stock,
        delivery_type=R.flatten_text(offer.get("itemDeliveryType")),
        rating=rating,
        review_count=review_count,
        url=page_link(f"/goods/id{goods_id}/", SITE_BASE, DEFAULT_ALLOWED_HOSTS) or None,
        image_url=_extract_card_image(text, scoped),
    )
    return card, warnings


# END_BLOCK_SEARCH_AND_CARD_PARSERS
