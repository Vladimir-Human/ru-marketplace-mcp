"""Pure Zdravcity (zdravcity.ru) Next.js ``__NEXT_DATA__`` parser and input validator.

Every function here is pure: no network, no asyncio, no FastMCP, no disk I/O.
Price-role invariants:
  - Direct warehouse online order price (``priceTypeID="1"`` when orderable)
    populates ``price_rub``. Zero, missing, out-of-stock, or booking-only items
    keep ``price_rub=None`` — never ``0``.
  - In-pharmacy reservation price (``priceTypeID="7"`` or booking-only items)
    stays separate in ``booking_price_rub`` with ``booking_only=True`` when
    warehouse ordering is unavailable.
  - Reviewer personal usernames are omitted at parse time (R-NO-PERSONAL-DATA).
  - Clinical leaflets and indication prose are ignored; catalog facts only.
"""
# START_MODULE_CONTRACT
# PURPOSE: Parse Zdravcity Next.js __NEXT_DATA__ search/card payloads and validate product aliases/URLs.
# SCOPE: Pure offline parsing, price-role separation, title dosage/pack extraction, wall detection and host checks.
# DEPENDS: mcp_core.kit, mcp_core.resilience; zdravcity_connector.models_output; stdlib collections.abc,json,math,re,typing,urllib.parse.
# LINKS: M-ZDRAVCITY-PARSER; M-ZDRAVCITY; M-KIT; M-RESILIENCE; R-NO-FABRICATION; R-NO-PERSONAL-DATA; R-NAV-HOSTS.invariant.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# parse_product_input: Validate Zdravcity product alias or host-checked /p_<alias>.html URL.
# looks_like_wall_html: Detect DDoS-Guard or captcha refusal pages lacking __NEXT_DATA__.
# extract_next_data: Extract and JSON-decode the __NEXT_DATA__ script tag.
# parse_title_pharmacy_facts: Extract explicit dosage, release form and pack count from title without guessing.
# parse_search_html: Parse Zdravcity search HTML into order-vs-booking-separated rows.
# parse_card_html: Parse Zdravcity productV2 card HTML and anonymized buyer reviews.
# END_MODULE_MAP

from __future__ import annotations

import json
import math
import re
import urllib.parse
from collections.abc import Mapping
from typing import Any

from mcp_core import resilience as R
from mcp_core.kit import page_link, url_on_hosts

from zdravcity_connector.models_output import (
    ZdravcityCardResponse,
    ZdravcityReviewOut,
    ZdravcitySearchItemOut,
)

SITE_BASE = "https://zdravcity.ru"
DEFAULT_ALLOWED_HOSTS: tuple[str, ...] = ("zdravcity.ru", "www.zdravcity.ru")

_ALIAS_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{2,220}$", re.IGNORECASE)
_PRODUCT_PATH_RE = re.compile(r"^/(?:r_[a-z0-9_-]+/)?p_([a-z0-9][a-z0-9_-]{2,220})\.html/?$", re.IGNORECASE)
_NEXT_OPEN_RE = re.compile(r'<script\b[^>]*\bid=["\']__NEXT_DATA__["\'][^>]*>', re.IGNORECASE)
_SCRIPT_CLOSE_RE = re.compile(r"</script>", re.IGNORECASE)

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
    "checking your browser",
    "проверка браузера",
    "доступ ограничен",
    "access denied",
    "smartcaptcha",
    "captcha",
)


# START_BLOCK_INPUT_VALIDATION
def parse_product_input(
    raw: str,
    *,
    allowed_hosts: tuple[str, ...] = DEFAULT_ALLOWED_HOSTS,
) -> str | None:
    """Validate a Zdravcity alias or host-checked ``/p_<alias>.html`` URL."""
    text = (raw or "").strip()
    if (
        not text
        or "\\" in text
        or ".." in text
        or "%2e" in text.lower()
        or any(ord(c) < 0x20 or ord(c) == 0x7F for c in text)
    ):
        return None
    if _ALIAS_RE.fullmatch(text):
        low = text.lower()
        return None if set(low) == {"0"} else low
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
    match = _PRODUCT_PATH_RE.fullmatch(parts.path)
    if not match:
        return None
    alias = match.group(1).lower()
    return None if set(alias) == {"0"} else alias


def _find_next_json_text(html: str) -> str | None:
    text = html or ""
    open_m = _NEXT_OPEN_RE.search(text)
    if not open_m:
        return None
    close_m = _SCRIPT_CLOSE_RE.search(text, open_m.end())
    if not close_m:
        return None
    return text[open_m.end() : close_m.start()]


def looks_like_wall_html(body: str) -> bool:
    """Return True when HTML lacks __NEXT_DATA__ and carries anti-bot wall markers."""
    if _find_next_json_text(body) is not None:
        return False
    head = body.lstrip()[:4000].lower()
    return any(marker in head for marker in _WALL_MARKERS)


def extract_next_data(html: str) -> dict[str, Any]:
    """Extract and parse ``<script id="__NEXT_DATA__">`` JSON from HTML."""
    raw_json = _find_next_json_text(html)
    if raw_json is None:
        raise ValueError("Zdravcity HTML is missing the __NEXT_DATA__ script block")
    try:
        payload = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Zdravcity __NEXT_DATA__ is not valid JSON ({exc.msg})") from exc
    if not isinstance(payload, dict):
        raise ValueError("Zdravcity __NEXT_DATA__ root is not a JSON object")
    return payload


# END_BLOCK_INPUT_VALIDATION


# START_BLOCK_FIELD_HELPERS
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


def _https_url_or_none(raw: Any) -> str | None:
    text = R.flatten_text(raw)
    if not text:
        return None
    try:
        parts = urllib.parse.urlsplit(text)
    except ValueError:
        return None
    return text if parts.scheme == "https" and bool(parts.hostname) else None


def _positive_rating(raw: Any, *, review_count: int | None = None) -> float | None:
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


def _extract_mnns(raw_mnns: Any) -> list[str]:
    if not isinstance(raw_mnns, list):
        return []
    out: list[str] = []
    for entry in raw_mnns:
        if isinstance(entry, Mapping):
            label = R.flatten_text(entry.get("title") or entry.get("name"))
            if label and label not in out:
                out.append(label)
    return out


def _extract_prescription(assignments: Any) -> bool | None:
    if not isinstance(assignments, list):
        return None
    for entry in assignments:
        if not isinstance(entry, Mapping):
            continue
        title = (R.flatten_text(entry.get("title")) or "").lower()
        text = (R.flatten_text(entry.get("text")) or "").lower()
        if "рецептур" in title or "рецепт" in text:
            if "без рецепта" in text:
                return False
            if "по рецепту" in text:
                return True
    return None


def _price_entry_amount(entry: Mapping[str, Any]) -> tuple[float | None, float | None]:
    max_qty = R.coerce_int(entry.get("maxQuantity"))
    if max_qty is not None and max_qty <= 0:
        return None, None
    price = R.coerce_price(entry.get("price"))
    old = R.coerce_price(entry.get("priceOld"))
    if old is not None and (price is None or old <= price):
        old = None
    return price, old


def _split_search_prices(
    raw: Mapping[str, Any],
) -> tuple[float | None, float | None, float | None, bool]:
    """Return ``(order_price, booking_price, old_price, booking_only)`` for a search row."""
    avail_order = raw.get("availableForOrder") if isinstance(raw.get("availableForOrder"), bool) else None
    avail_book = raw.get("availableForBooking") if isinstance(raw.get("availableForBooking"), bool) else None
    only_book_flag = bool(raw.get("hasOnlyBookingPrices"))
    booking_only = only_book_flag or (avail_order is False and avail_book is True)

    raw_prices_val = raw.get("prices")
    raw_prices: list[Any] = raw_prices_val if isinstance(raw_prices_val, list) else []
    by_type = {
        str(p.get("priceTypeID")): p for p in raw_prices if isinstance(p, Mapping) and p.get("priceTypeID") is not None
    }

    if booking_only:
        p1 = by_type.get("1")
        b_price, b_old = _price_entry_amount(p1) if p1 else (R.coerce_price(raw.get("price")), None)
        if b_price is None:
            p7 = by_type.get("7")
            if p7:
                b_price, b_old = _price_entry_amount(p7)
        return None, b_price, b_old, True

    order_price: float | None = None
    old_price: float | None = None
    if avail_order is not False:
        p1 = by_type.get("1")
        if p1:
            order_price, old_price = _price_entry_amount(p1)
        else:
            order_price = R.coerce_price(raw.get("price"))
            raw_old = R.coerce_price(raw.get("priceOld"))
            old_price = raw_old if (raw_old is not None and order_price is not None and raw_old > order_price) else None

    book_price: float | None = None
    p7 = by_type.get("7")
    if p7 and avail_book is not False:
        book_price, _ = _price_entry_amount(p7)

    return order_price, book_price, old_price, False


# END_BLOCK_FIELD_HELPERS


# START_BLOCK_SEARCH_AND_CARD_PARSERS
def _parse_search_item(raw: Mapping[str, Any]) -> ZdravcitySearchItemOut | None:
    title = R.flatten_text(raw.get("name") or raw.get("title"))
    alias = R.flatten_text(raw.get("alias"))
    if not title or not alias:
        return None
    sku = R.flatten_text(raw.get("sku")) or ""
    avail_order = raw.get("availableForOrder") if isinstance(raw.get("availableForOrder"), bool) else None
    avail_book = raw.get("availableForBooking") if isinstance(raw.get("availableForBooking"), bool) else None
    max_qty = R.coerce_int(raw.get("maxQuantity"))
    order_price, book_price, old_price, booking_only = _split_search_prices(raw)
    in_stock: bool | None = None
    if avail_order is not None or avail_book is not None:
        in_stock = bool(avail_order or avail_book) and (max_qty is None or max_qty > 0)
    if in_stock is False:
        order_price = None
        book_price = None
        old_price = None

    brand_obj = raw.get("brand")
    brand = R.flatten_text(brand_obj.get("name")) if isinstance(brand_obj, Mapping) else R.flatten_text(brand_obj)
    dosage, release_form, pack_count = parse_title_pharmacy_facts(title)
    rel_url = R.flatten_text(raw.get("url")) or f"/p_{alias}.html"
    return ZdravcitySearchItemOut(
        sku=sku,
        alias=alias,
        title=title,
        dosage=dosage,
        release_form=release_form,
        pack_count=pack_count,
        active_substances=_extract_mnns(raw.get("mnns")),
        brand=brand,
        price_rub=order_price,
        booking_price_rub=book_price,
        booking_only=booking_only,
        old_price_rub=old_price,
        in_stock=in_stock,
        available_for_order=avail_order,
        available_for_booking=avail_book,
        expiration_date=R.flatten_text(raw.get("expirationDate")),
        url=page_link(rel_url, SITE_BASE, DEFAULT_ALLOWED_HOSTS) or None,
        image_url=_https_url_or_none(raw.get("image")),
    )


def parse_search_html(
    html: str,
) -> tuple[list[ZdravcitySearchItemOut], int | None, int | None, str | None, list[str]]:
    """Parse Zdravcity search page HTML into typed rows, totals, page count, region and warnings."""
    data = extract_next_data(html)
    props = data.get("props")
    page_props = props.get("pageProps") if isinstance(props, Mapping) else None
    if not isinstance(page_props, Mapping):
        raise ValueError("Zdravcity __NEXT_DATA__ is missing props.pageProps")
    raw_products = page_props.get("products")
    if not isinstance(raw_products, list):
        raise ValueError("Zdravcity pageProps.products is not a list")

    total = R.coerce_int(page_props.get("total"))
    raw_pagination = page_props.get("pagination")
    pagination: Mapping[str, Any] = raw_pagination if isinstance(raw_pagination, Mapping) else {}
    pages_count = R.coerce_int(pagination.get("pagesCount"))
    raw_region = page_props.get("region")
    region_obj: Mapping[str, Any] = raw_region if isinstance(raw_region, Mapping) else {}
    region_label = R.flatten_text(region_obj.get("name"))

    items: list[ZdravcitySearchItemOut] = []
    warnings: list[str] = []
    seen: set[str] = set()
    for entry in raw_products:
        if not isinstance(entry, Mapping):
            warnings.append("search_item_skipped: non-object entry")
            continue
        item = _parse_search_item(entry)
        if item is None:
            warnings.append("search_item_skipped: missing alias or title")
            continue
        if item.alias in seen:
            continue
        seen.add(item.alias)
        items.append(item)

    return items, total, pages_count, region_label, warnings


def _parse_card_prices(
    raw_prices: Any,
) -> tuple[float | None, float | None, float | None, bool, bool, bool, str | None]:
    """Return ``(order_price, booking_price, old_price, booking_only, avail_order, avail_book, exp_date)``."""
    order_price: float | None = None
    order_old: float | None = None
    book_price: float | None = None
    book_old: float | None = None
    exp_date: str | None = None

    if isinstance(raw_prices, list):
        for entry in raw_prices:
            if not isinstance(entry, Mapping):
                continue
            raw_deliveries = entry.get("deliveries")
            deliveries = (
                [str(d).lower() for d in raw_deliveries if isinstance(d, str)]
                if isinstance(raw_deliveries, list)
                else []
            )
            price, old = _price_entry_amount(entry)
            if price is None:
                continue
            is_order = any(d in ("courier", "pickup") for d in deliveries) or (
                str(entry.get("priceTypeID")) == "1" and "booking" not in deliveries
            )
            is_booking = "booking" in deliveries or str(entry.get("priceTypeID")) == "7"
            if is_order and order_price is None:
                order_price, order_old = price, old
                exp_date = R.flatten_text(entry.get("expirationDate")) or exp_date
            elif is_booking and book_price is None:
                book_price, book_old = price, old
                if exp_date is None:
                    exp_date = R.flatten_text(entry.get("expirationDate"))

    avail_order = order_price is not None
    avail_book = book_price is not None
    booking_only = (not avail_order) and avail_book
    old_price = order_old if avail_order else book_old
    return order_price, book_price, old_price, booking_only, avail_order, avail_book, exp_date


def _parse_reviews(raw_reviews: Any, limit: int = 10) -> list[ZdravcityReviewOut]:
    """Parse Zdravcity card reviews while strictly omitting personal usernames (R-NO-PERSONAL-DATA)."""
    if not isinstance(raw_reviews, list):
        return []
    out: list[ZdravcityReviewOut] = []
    for entry in raw_reviews:
        if not isinstance(entry, Mapping):
            continue
        text = R.flatten_text(entry.get("message") or entry.get("text"))
        rating = _positive_rating(entry.get("rate") or entry.get("rating"))
        date = R.flatten_text(entry.get("date"))
        if not any((text, rating is not None)):
            continue
        out.append(ZdravcityReviewOut(rating=rating, date=date, text=text))
        if len(out) >= limit:
            break
    return out


def _is_explicit_oos_entry(entry: Any) -> bool:
    """Return True only when a price entry explicitly signals zero stock or empty deliveries."""
    if not isinstance(entry, Mapping):
        return False
    mq = R.coerce_int(entry.get("maxQuantity"))
    if mq is not None and mq <= 0:
        return True
    deliveries = entry.get("deliveries")
    return isinstance(deliveries, list) and len(deliveries) == 0


def parse_card_html(html: str, *, expected_alias: str | None = None) -> tuple[ZdravcityCardResponse, list[str]]:
    """Parse Zdravcity product card HTML (``productV2``) into ``ZdravcityCardResponse``."""
    data = extract_next_data(html)
    props = data.get("props")
    page_props = props.get("pageProps") if isinstance(props, Mapping) else None
    if not isinstance(page_props, Mapping):
        raise ValueError("Zdravcity card __NEXT_DATA__ is missing props.pageProps")
    pv2 = page_props.get("productV2")
    if not isinstance(pv2, Mapping):
        raise ValueError("Zdravcity card pageProps is missing productV2")
    attrs = pv2.get("attributes")
    if not isinstance(attrs, Mapping):
        raise ValueError("Zdravcity productV2 is missing attributes")

    title = R.flatten_text(attrs.get("name"))
    alias = R.flatten_text(attrs.get("alias"))
    if not title or not alias:
        raise ValueError("Zdravcity productV2.attributes is missing name or alias")
    if expected_alias is not None and alias.lower() != expected_alias.lower():
        raise ValueError(f"Zdravcity card alias mismatch: expected {expected_alias}, got {alias}")

    warnings: list[str] = []
    raw_prices = pv2.get("prices")
    order_p, book_p, old_p, booking_only, avail_order, avail_book, exp_date = _parse_card_prices(raw_prices)
    in_stock = avail_order or avail_book
    if order_p is None and book_p is None:
        explicit_oos = isinstance(raw_prices, list) and (
            not raw_prices or all(_is_explicit_oos_entry(entry) for entry in raw_prices)
        )
        if explicit_oos:
            warnings.append("info:out_of_stock: Zdravcity reports item currently out of stock")
        else:
            warnings.append("no_price: Zdravcity card returned no readable order or booking price")

    brand_obj = pv2.get("brand")
    brand = R.flatten_text(brand_obj.get("name")) if isinstance(brand_obj, Mapping) else None
    producer_obj = attrs.get("producer")
    manufacturer = R.flatten_text(producer_obj.get("name")) if isinstance(producer_obj, Mapping) else None
    country = R.flatten_text(producer_obj.get("country")) if isinstance(producer_obj, Mapping) else None

    images = attrs.get("images")
    image_url: str | None = None
    if isinstance(images, list):
        for img in images:
            if isinstance(img, Mapping):
                image_url = _https_url_or_none(img.get("src"))
                if image_url:
                    break

    dosage, release_form, pack_count = parse_title_pharmacy_facts(title)
    rel_url = R.flatten_text(attrs.get("url")) or f"/p_{alias}.html"
    review_count = R.coerce_int(attrs.get("reviewsCount"))
    is_vital = attrs.get("vital") if isinstance(attrs.get("vital"), bool) else None

    card = ZdravcityCardResponse(
        status="success",
        sku=R.flatten_text(attrs.get("sku")) or "",
        alias=alias,
        title=title,
        dosage=dosage,
        release_form=release_form,
        pack_count=pack_count,
        active_substances=_extract_mnns(attrs.get("mnns")),
        brand=brand,
        manufacturer=manufacturer,
        country=country,
        prescription_required=_extract_prescription(attrs.get("assignments")),
        is_vital=is_vital,
        price_rub=order_p,
        booking_price_rub=book_p,
        booking_only=booking_only,
        old_price_rub=old_p,
        in_stock=in_stock,
        available_for_order=avail_order,
        available_for_booking=avail_book,
        expiration_date=exp_date,
        rating=_positive_rating(attrs.get("rating"), review_count=review_count),
        review_count=review_count,
        url=page_link(rel_url, SITE_BASE, DEFAULT_ALLOWED_HOSTS) or None,
        image_url=image_url,
        reviews=_parse_reviews(pv2.get("reviews")),
    )
    return card, warnings


# END_BLOCK_SEARCH_AND_CARD_PARSERS
