"""Pure HTML parser for KNS (kns.ru) search, catalog, and product card pages.

No network, no asyncio, no FastMCP — pure functions tested directly against
trimmed real captures so upstream markup drift surfaces offline.

Key upstream behaviours encoded here (verified live 2026-12-03):
  1. **Zero-match promo trap:** when ``/search.aspx?s_word=...`` finds nothing,
     KNS renders ``div.alert-danger`` ("На данный момент не найдено товаров...")
     and ``data-totalrecords="0"``, AND THEN renders unrelated ``spec_offers``
     items (``data-ga-list-id="spec_offers"``) inside ``#glist``. This parser
     returns ``ParseStatus.EMPTY`` with zero items and rejects ``spec_offers``.
  2. **Three price roles:** everyday retail price (``goods-price1`` / ``price-val``),
     conditional club price (``Клубная цена`` in ``.price-club-block``), and
     struck-through reference price (``goods-price-old`` / ``price-old``). All
     three stay separate; missing or ambiguous values become ``None``, never ``0``.
  3. **Scoped card parsing:** product cards embed related-product carousels
     outside ``schema.org/Product`` with their own codes and prices. Card fields
     are read strictly inside the main ``schema.org/Product`` container.
"""
# START_MODULE_CONTRACT
# PURPOSE: Parse KNS search/catalog listings and product cards purely from UTF-8 HTML.
# SCOPE: Slug/URL host validation, captcha detection, search/catalog rows, scoped product cards.
# DEPENDS: stdlib enum,html,math,re,typing,urllib.parse; mcp_core.kit, mcp_core.resilience.
# LINKS: M-KNS; M-KNS-PARSER; M-RESILIENCE; M-KIT; R-NO-FABRICATION; R-INPUT-TRUST; R-OUTPUT-PAGE-URLS.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# ParseStatus: Enumerate search/card parse outcomes (OK, EMPTY, NO_PRODUCTS_FOUND, EMPTY_CARD, CAPTCHA).
# extract_slug: Host- and shape-validate a KNS product slug or /product/<slug>/ URL.
# card_url: Build canonical https://www.kns.ru/product/<slug>/ URL.
# catalog_page_url: Append /page<N>/ cleanly to a validated KNS /catalog/... URL.
# looks_like_captcha: Distinguish real bot-challenge pages from normal KNS markup.
# parse_search: Extract listing rows, prices, stock, ratings, and pagination from search/catalog HTML.
# parse_card: Extract scoped product detail, prices, VAT note, stock, and ratings from card HTML.
# END_MODULE_MAP

from __future__ import annotations

import html as html_lib
import math
import re
import urllib.parse
from enum import StrEnum
from typing import Any

from mcp_core import resilience as R
from mcp_core.kit import page_link, url_on_hosts

SITE_BASE = "https://www.kns.ru"
ALLOWED_HOSTS: tuple[str, ...] = ("www.kns.ru", "kns.ru")
IMAGE_HOSTS: tuple[str, ...] = ("cdn.kns.ru", "www.kns.ru", "kns.ru")

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,180}$")
_PRODUCT_PATH_RE = re.compile(r"^/product/([a-z0-9][a-z0-9_-]{0,180})/?$", re.IGNORECASE)
_CATALOG_PAGE_RE = re.compile(r"/page\d+/?$", re.IGNORECASE)
_DIV_TAG_RE = re.compile(r"<(/?)div\b[^>]*>", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")

# Genuine anti-bot / WAF challenge markers only (never bare "captcha", because
# KNS ships an error-report modal referencing /captcha.aspx on normal pages).
_CAPTCHA_MARKERS: tuple[str, ...] = (
    "cf-browser-verification",
    "challenge-platform",
    "__cf_chl_opt",
    "qrator",
    "ddos-guard",
    "smartcaptcha",
    'id="challenge-form"',
    "just a moment...",
    "проверка браузера",
)


class ParseStatus(StrEnum):
    OK = "ok"
    EMPTY = "empty"
    NO_PRODUCTS_FOUND = "no_products_found"
    EMPTY_CARD = "empty_card"
    CAPTCHA = "captcha"


# START_BLOCK_URL_VALIDATION


def extract_slug(slug_or_url: str) -> str | None:
    """Validate and return a lowercase KNS product slug, or None if invalid/off-host."""
    raw = (slug_or_url or "").strip()
    if not raw or "\\" in raw:
        return None
    low = raw.lower()
    if _SLUG_RE.fullmatch(low):
        return None if set(low) == {"0"} else low
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return None
    if raw.startswith("/") and not raw.startswith("//"):
        path = parts.path
    elif url_on_hosts(raw, ALLOWED_HOSTS, allow_schemeless=True):
        parsed = parts if parts.scheme else urllib.parse.urlsplit("https://" + raw)
        path = parsed.path
    else:
        return None
    match = _PRODUCT_PATH_RE.fullmatch(path)
    if not match:
        return None
    slug = match.group(1).lower()
    return None if set(slug) == {"0"} else slug


def card_url(slug: str) -> str:
    """Canonical KNS product page URL for an already-validated slug."""
    return f"{SITE_BASE}/product/{slug}/"


def catalog_page_url(base_url: str, page: int) -> str:
    """Build page N URL for a KNS /catalog/... redirect target."""
    parts = urllib.parse.urlsplit(base_url)
    path = _CATALOG_PAGE_RE.sub("", parts.path).rstrip("/") + "/"
    if page > 1:
        path = f"{path}page{page}/"
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, parts.query, ""))


# END_BLOCK_URL_VALIDATION
# START_BLOCK_HTML_HELPERS


def _clean_text(fragment: str) -> str:
    """Strip HTML tags, decode entities, and collapse whitespace."""
    if not fragment:
        return ""
    text = html_lib.unescape(_HTML_TAG_RE.sub(" ", fragment))
    return _WS_RE.sub(" ", text).strip()


def _extract_balanced_div(html: str, start_idx: int) -> str | None:
    """Return the balanced <div>...</div> starting at ``start_idx``, or None."""
    if start_idx < 0:
        return None
    depth = 0
    for match in _DIV_TAG_RE.finditer(html, start_idx):
        if match.group(1):
            depth -= 1
            if depth == 0:
                return html[start_idx : match.end()]
        else:
            depth += 1
    return None


def _extract_div_blocks(html: str, marker: str) -> list[str]:
    """Extract every top-level balanced <div> beginning with ``marker``."""
    blocks: list[str] = []
    pos = 0
    while True:
        idx = html.find(marker, pos)
        if idx == -1:
            break
        block = _extract_balanced_div(html, idx)
        if block is None:
            break
        blocks.append(block)
        pos = idx + len(block)
    return blocks


def _meta_content(block: str, itemprop: str) -> str:
    """Read ``content`` from a ``<meta itemprop="...">`` tag (either attr order)."""
    m = re.search(
        rf'<meta\b[^>]*\bitemprop=["\']{re.escape(itemprop)}["\'][^>]*\bcontent=["\']([^"\']*)["\']',
        block,
        re.IGNORECASE,
    ) or re.search(
        rf'<meta\b[^>]*\bcontent=["\']([^"\']*)["\'][^>]*\bitemprop=["\']{re.escape(itemprop)}["\']',
        block,
        re.IGNORECASE,
    )
    return html_lib.unescape(m.group(1)).strip() if m else ""


def _parse_discount_percent(raw: str) -> float | None:
    """Parse KNS discount badges like '9,09%' or '12.28%' into a positive float."""
    cleaned = _clean_text(raw).replace("%", "").replace(",", ".").strip()
    if not cleaned:
        return None
    match = re.fullmatch(r"\d+(?:\.\d{1,2})?", cleaned)
    if not match:
        return None
    value = float(cleaned)
    return value if 0 < value < 100 else None


def _stock_from_label(label: str) -> bool | None:
    """Map KNS availability text to an honest tri-state bool."""
    low = label.strip().lower()
    if not low:
        return None
    if any(tok in low for tok in ("нет в наличии", "снят", "ожидается", "под заказ", "отсутств", "архив")):
        return False
    if "в наличии" in low:
        return True
    return None


def _stock_from_schema(availability_url: str) -> bool | None:
    """Map schema.org availability URI to a tri-state bool."""
    low = availability_url.strip().lower()
    if not low:
        return None
    if low.endswith(("/instock", "/limitedavailability", "/onlineonly", "/instoreonly")):
        return True
    if low.endswith(("/soldout", "/outofstock", "/discontinued", "/preorder", "/backorder")):
        return False
    return None


def _image_url(raw: str) -> str:
    """Keep real KNS product image URLs; drop lazy-load placeholder GIFs."""
    cleaned = html_lib.unescape(raw or "").strip()
    if not cleaned or "wait-load-img" in cleaned or cleaned.endswith("/0.gif"):
        return ""
    return page_link(cleaned, SITE_BASE, IMAGE_HOSTS)


def _strip_id_div(html: str, div_id: str) -> str:
    """Remove a balanced <div ... id="div_id">...</div> block when present."""
    match = re.search(rf'<div\b[^>]*\bid=["\']{re.escape(div_id)}["\'][^>]*>', html, re.IGNORECASE)
    if not match:
        return html
    block = _extract_balanced_div(html, match.start())
    return html.replace(block, "") if block else html


def looks_like_captcha(html: str) -> bool:
    """True when ``html`` is a bot-challenge wall rather than a KNS page."""
    if not html:
        return False
    low = html.lower()
    if 'id="glist"' in low or 'itemtype="http://schema.org/product"' in low:
        return False
    return any(marker in low for marker in _CAPTCHA_MARKERS)


# END_BLOCK_HTML_HELPERS
# START_BLOCK_SEARCH_PARSER


def _parse_listing_item(block: str) -> dict[str, Any] | None:
    """Parse one ``div.goods-item`` block, rejecting promo/recommendation tiles."""
    list_m = re.search(r'data-ga-list-id=["\']([^"\']+)["\']', block, re.IGNORECASE)
    if list_m and list_m.group(1).strip().lower() in {"spec_offers", "recommendations", "viewed"}:
        return None

    name_m = re.search(
        r'<a\b[^>]*href=["\']([^"\']+)["\'][^>]*class=["\'][^"\']*\bgoods-name\b[^"\']*["\'][^>]*>(.*?)</a>',
        block,
        re.S | re.IGNORECASE,
    ) or re.search(
        r'<a\b[^>]*class=["\'][^"\']*\bgoods-name\b[^"\']*["\'][^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
        block,
        re.S | re.IGNORECASE,
    )
    href = html_lib.unescape(name_m.group(1)).strip() if name_m else ""
    title = _clean_text(name_m.group(2)) if name_m else ""
    slug = extract_slug(href) or ""
    url = card_url(slug) if slug else page_link(href, SITE_BASE, ALLOWED_HOSTS)

    code_m = re.search(r'<span\b[^>]*class=["\'][^"\']*\bgoods-code\b[^"\']*["\'][^>]*>(.*?)</span>', block, re.S)
    ga_id_m = re.search(r'data-ga-id=["\'](\d+)["\']', block, re.IGNORECASE)
    product_id = _clean_text(code_m.group(1)) if code_m else (ga_id_m.group(1) if ga_id_m else "")
    if product_id and not product_id.isdigit():
        digits = re.search(r"\d+", product_id)
        product_id = digits.group(0) if digits else ""

    annt_m = re.search(r'<div\b[^>]*class=["\'][^"\']*\bgoods-annt\b[^"\']*["\'][^>]*>(.*?)</div>', block, re.S)
    spec_summary = _clean_text(annt_m.group(1)) if annt_m else ""

    status_m = re.search(r'<span\b[^>]*class=["\'][^"\']*\bgoods-status\b[^"\']*["\'][^>]*>(.*?)</span>', block, re.S)
    availability = _clean_text(status_m.group(1)) if status_m else ""
    in_stock = _stock_from_label(availability)

    rating_m = re.search(r'<span\b[^>]*itemprop=["\']ratingValue["\'][^>]*>(.*?)</span>', block, re.S | re.IGNORECASE)
    review_m = re.search(r'<span\b[^>]*itemprop=["\']reviewCount["\'][^>]*>(.*?)</span>', block, re.S | re.IGNORECASE)
    rating = R.coerce_rating(_clean_text(rating_m.group(1))) if rating_m else None
    review_count = R.coerce_int(_clean_text(review_m.group(1))) if review_m else None

    price_m = re.search(r'<span\b[^>]*class=["\'][^"\']*\bgoods-price1\b[^"\']*["\'][^>]*>(.*?)</span>', block, re.S)
    price_raw = _clean_text(price_m.group(1)) if price_m else ""
    price_rub = R.coerce_price(price_raw) if price_raw else None
    price_refused = price_raw if (price_raw and price_rub is None) else ""

    old_m = re.search(
        r'<span\b[^>]*class=["\'][^"\']*\bgoods-price-old\b[^"\']*["\'][^>]*>(.*?)</span>\s*(?:руб\.?)?',
        block,
        re.S,
    )
    if old_m:
        # Handle nested <span>24 997</span> inside goods-price-old
        old_span_m = re.search(
            r'class=["\'][^"\']*\bgoods-price-old\b[^"\']*["\'][^>]*>(.*?)</span>\s*руб', block, re.S
        )
        old_raw = _clean_text(old_span_m.group(1) if old_span_m else old_m.group(1))
    else:
        old_raw = ""
    old_price_rub = R.coerce_price(old_raw) if old_raw else None
    old_refused = old_raw if (old_raw and old_price_rub is None) else ""

    disc_m = re.search(
        r'<span\b[^>]*class=["\'][^"\']*\bgoods-sale-persent\b[^"\']*["\'][^>]*>(.*?)</span>', block, re.S
    )
    discount_percent = _parse_discount_percent(disc_m.group(1)) if disc_m else None

    club_block_m = re.search(
        r'<span\b[^>]*class=["\'][^"\']*\bbg-price-club-top\b[^"\']*["\'][^>]*>(.*?)</span>\s*(?:<span[^>]*bg-price-club\b)',
        block,
        re.S,
    )
    if not club_block_m:
        club_block_m = re.search(
            r'class=["\'][^"\']*\bbg-price-club-top\b[^"\']*["\'][^>]*>\s*([^<]+?)\s*(?:<span|</span>)',
            block,
            re.S,
        )
    club_raw = _clean_text(club_block_m.group(1)) if club_block_m else ""
    club_price_rub = R.coerce_price(club_raw) if club_raw else None
    club_refused = club_raw if (club_raw and club_price_rub is None) else ""

    img_m = re.search(r'<img\b[^>]*\bsrc=["\']([^"\']+)["\']', block, re.IGNORECASE)
    image = _image_url(img_m.group(1)) if img_m else ""

    if not (title or product_id or slug):
        return None

    return {
        "product_id": product_id,
        "slug": slug,
        "title": title,
        "spec_summary": spec_summary,
        "price_rub": price_rub,
        "club_price_rub": club_price_rub,
        "old_price_rub": old_price_rub,
        "discount_percent": discount_percent,
        "in_stock": in_stock,
        "availability": availability,
        "rating": rating,
        "review_count": review_count,
        "url": url,
        "image": image,
        "price_text": price_refused,
        "club_price_text": club_refused,
        "old_price_text": old_refused,
    }


# START_CONTRACT: parse_search
# PURPOSE: Parse KNS search or catalog HTML into structured rows and honest pagination/empty status.
# INPUTS: Raw UTF-8 HTML text and requested 1-based page number.
# OUTPUTS: Dict with status, items, total, page, page_count, has_next_page.
# SIDE_EFFECTS: None (pure function).
# END_CONTRACT: parse_search
def parse_search(html: str, *, page: int = 1) -> dict[str, Any]:
    """Parse KNS ``/search.aspx`` or ``/catalog/...`` HTML into items and metadata."""
    if looks_like_captcha(html):
        return {
            "status": ParseStatus.CAPTCHA,
            "items": [],
            "total": None,
            "page": page,
            "page_count": None,
            "has_next_page": False,
        }

    pag_m = re.search(r'<div\b[^>]*class=["\'][^"\']*\bpagination\b[^"\']*["\'][^>]*>', html, re.IGNORECASE)
    total: int | None = None
    pg_size: int | None = None
    pag_block = ""
    if pag_m:
        tag = pag_m.group(0)
        tot_m = re.search(r'data-totalrecords=["\'](\d+)["\']', tag, re.IGNORECASE)
        sz_m = re.search(r'data-pgsize=["\'](\d+)["\']', tag, re.IGNORECASE)
        total = int(tot_m.group(1)) if tot_m else None
        pg_size = int(sz_m.group(1)) if sz_m else None
        pag_block = _extract_balanced_div(html, pag_m.start()) or ""

    has_empty_banner = bool(
        re.search(
            r'class=["\'][^"\']*\balert-danger\b[^"\']*["\'][^>]*>[^<]*не\s+найдено\s+товаров',
            html,
            re.IGNORECASE | re.S,
        )
    )
    if has_empty_banner or total == 0:
        return {
            "status": ParseStatus.EMPTY,
            "items": [],
            "total": 0,
            "page": page,
            "page_count": 0,
            "has_next_page": False,
        }

    page_count: int | None = None
    if total is not None and pg_size and pg_size > 0:
        page_count = max(1, math.ceil(total / pg_size))
    elif pag_block:
        nums = [
            int(n) for n in re.findall(r'class=["\'][^"\']*\bpage-link\b[^"\']*["\'][^>]*>\s*(\d+)\s*</', pag_block)
        ]
        if nums:
            page_count = max(nums)

    raw_blocks = _extract_div_blocks(html, '<div class="goods-item ')
    items: list[dict[str, Any]] = []
    for block in raw_blocks:
        parsed = _parse_listing_item(block)
        if parsed is not None:
            items.append(parsed)

    if not items:
        if page_count is not None and page > page_count:
            return {
                "status": ParseStatus.EMPTY,
                "items": [],
                "total": total,
                "page": page,
                "page_count": page_count,
                "has_next_page": False,
            }
        return {
            "status": ParseStatus.NO_PRODUCTS_FOUND,
            "items": [],
            "total": total,
            "page": page,
            "page_count": page_count,
            "has_next_page": False,
        }

    has_next = bool(page_count is not None and page < page_count)
    return {
        "status": ParseStatus.OK,
        "items": items,
        "total": total if total is not None else len(items),
        "page": page,
        "page_count": page_count,
        "has_next_page": has_next,
    }


# END_BLOCK_SEARCH_PARSER
# START_BLOCK_CARD_PARSER


def _extract_labeled_row(block: str, label: str) -> str:
    """Extract the sibling span value next to a bold label like 'Самовывоз:' or 'Доставка:'."""
    m = re.search(
        rf">{re.escape(label)}</span>\s*<span\b[^>]*>(.*?)</span>",
        block,
        re.S | re.IGNORECASE,
    )
    return _clean_text(m.group(1)) if m else ""


# START_CONTRACT: parse_card
# PURPOSE: Parse one KNS product card HTML strictly within the main schema.org/Product container.
# INPUTS: Raw UTF-8 card HTML and optional canonical slug.
# OUTPUTS: Dict with status and typed card fields; missing prices stay None.
# SIDE_EFFECTS: None (pure function).
# END_CONTRACT: parse_card
def parse_card(html: str, *, slug: str = "") -> dict[str, Any]:
    """Parse a KNS ``/product/<slug>/`` page, scoped strictly to ``schema.org/Product``."""
    if looks_like_captcha(html):
        return {"status": ParseStatus.CAPTCHA}

    prod_attr = re.search(r'itemtype=["\']https?://schema\.org/Product["\']', html, re.IGNORECASE)
    if not prod_attr:
        return {"status": ParseStatus.EMPTY_CARD}
    prod_start = html.rfind("<div", 0, prod_attr.start())
    prod_block = _extract_balanced_div(html, prod_start)
    if not prod_block:
        return {"status": ParseStatus.EMPTY_CARD}
    prod_block = _strip_id_div(prod_block, "GoodsRecommendations")

    h1_m = re.search(r"<h1\b[^>]*>(.*?)</h1>", prod_block, re.S | re.IGNORECASE)
    title = _clean_text(h1_m.group(1)) if h1_m else ""
    brand = _meta_content(prod_block, "brand")
    spec_summary = _meta_content(prod_block, "description")
    product_id = _meta_content(prod_block, "sku")
    if not product_id:
        code_m = re.search(r"Код\s+товара\s*:\s*(\d+)", prod_block)
        product_id = code_m.group(1) if code_m else ""

    offers_attr = re.search(r'itemprop=["\']offers["\']', prod_block, re.IGNORECASE)
    offers_block = ""
    if offers_attr:
        off_start = prod_block.rfind("<div", 0, offers_attr.start())
        offers_block = _extract_balanced_div(prod_block, off_start) or ""
    price_scope = offers_block or prod_block

    val_m = re.search(r'<span\b[^>]*class=["\'][^"\']*\bprice-val\b[^"\']*["\'][^>]*>(.*?)</span>', price_scope, re.S)
    price_raw = _clean_text(val_m.group(1)) if val_m else _meta_content(price_scope, "price")
    price_rub = R.coerce_price(price_raw) if price_raw else None
    price_refused = price_raw if (price_raw and price_rub is None) else ""

    old_m = re.search(r'<span\b[^>]*class=["\'][^"\']*\bprice-old\b[^"\']*["\'][^>]*>(.*?)</span>', price_scope, re.S)
    old_raw = _clean_text(old_m.group(1)) if old_m else ""
    old_price_rub = R.coerce_price(old_raw) if old_raw else None
    old_refused = old_raw if (old_raw and old_price_rub is None) else ""

    disc_m = re.search(
        r'<span\b[^>]*class=["\'][^"\']*\bgoods-sale-persent\b[^"\']*["\'][^>]*>(.*?)</span>', price_scope, re.S
    )
    discount_percent = _parse_discount_percent(disc_m.group(1)) if disc_m else None

    club_m = re.search(
        r'class=["\'][^"\']*\bbg-price-club-top\b[^"\']*["\'][^>]*>\s*([^<]+?)\s*(?:<span|</span>)',
        price_scope,
        re.S,
    )
    club_raw = _clean_text(club_m.group(1)) if club_m else ""
    club_price_rub = R.coerce_price(club_raw) if club_raw else None
    club_refused = club_raw if (club_raw and club_price_rub is None) else ""

    vat_m = re.search(r'<span\b[^>]*class=["\'][^"\']*\bprice-org\b[^"\']*["\'][^>]*>(.*?)</span>', price_scope, re.S)
    vat_note = _clean_text(vat_m.group(1)) if vat_m else ""

    avail_schema = _meta_content(price_scope, "availability")
    st_m = re.search(r'<span\b[^>]*class=["\'][^"\']*\bgoods-status\b[^"\']*["\'][^>]*>(.*?)</span>', price_scope, re.S)
    availability = _clean_text(st_m.group(1)) if st_m else ""
    in_stock = _stock_from_schema(avail_schema)
    if in_stock is None:
        in_stock = _stock_from_label(availability)

    pickup_info = _extract_labeled_row(price_scope, "Самовывоз:")
    delivery_info = _extract_labeled_row(price_scope, "Доставка:")

    link_m = re.search(r'<link\b[^>]*itemprop=["\']url["\'][^>]*href=["\']([^"\']+)["\']', price_scope, re.IGNORECASE)
    canon_href = html_lib.unescape(link_m.group(1)).strip() if link_m else ""
    resolved_slug = slug or extract_slug(canon_href) or ""
    url = card_url(resolved_slug) if resolved_slug else page_link(canon_href, SITE_BASE, ALLOWED_HOSTS)

    rating: float | None = None
    review_count: int | None = None
    agg_m = re.search(r'itemprop=["\']aggregateRating["\']', prod_block, re.IGNORECASE)
    if agg_m:
        agg_start = prod_block.rfind("<div", 0, agg_m.start())
        agg_block = _extract_balanced_div(prod_block, agg_start) or prod_block[agg_m.start() : agg_m.start() + 500]
        rating = R.coerce_rating(_meta_content(agg_block, "ratingValue"))
        review_count = R.coerce_int(_meta_content(agg_block, "ratingCount"))

    image = ""
    big_m = re.search(r'id=["\']AbigImage["\']', prod_block, re.IGNORECASE)
    if big_m:
        big_start = prod_block.rfind("<div", 0, big_m.start())
        big_block = _extract_balanced_div(prod_block, big_start) or ""
        img_m = re.search(r'<img\b[^>]*\bsrc=["\']([^"\']+)["\']', big_block, re.IGNORECASE)
        if img_m:
            image = _image_url(img_m.group(1))

    description = ""
    desc_m = re.search(r'id=["\']goodsinfo["\']', prod_block, re.IGNORECASE)
    if desc_m:
        desc_start = prod_block.rfind("<div", 0, desc_m.start())
        desc_block = _extract_balanced_div(prod_block, desc_start) or ""
        description = _clean_text(desc_block)
        if description.lower().startswith("описание "):
            description = description[len("описание ") :].strip()
        if len(description) > 1200:
            description = description[:1197].rstrip() + "..."

    return {
        "status": ParseStatus.OK,
        "product_id": product_id,
        "slug": resolved_slug,
        "title": title,
        "brand": brand,
        "spec_summary": spec_summary,
        "description": description,
        "price_rub": price_rub,
        "club_price_rub": club_price_rub,
        "old_price_rub": old_price_rub,
        "discount_percent": discount_percent,
        "vat_note": vat_note,
        "in_stock": in_stock,
        "availability": availability,
        "pickup_info": pickup_info,
        "delivery_info": delivery_info,
        "rating": rating,
        "review_count": review_count,
        "url": url,
        "image": image,
        "price_text": price_refused,
        "club_price_text": club_refused,
        "old_price_text": old_refused,
    }


# END_BLOCK_CARD_PARSER
