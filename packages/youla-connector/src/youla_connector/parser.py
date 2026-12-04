"""Pure Youla.ru payload parsers and input validators.

Every function here is pure: no network, no asyncio, no FastMCP, no disk I/O.
Youla stores money in integer kopecks (100 kopecks = 1 RUB) and uses ``0`` /
``"Бесплатно"`` for free or negotiable ads. Free and missing prices always
normalize to ``None`` (never ``0``). Private seller names, phones, emails and
private account ids are withheld via ``youla_connector.privacy``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Parse Youla GraphQL search and v1 card JSON payloads and validate listing/city inputs.
# SCOPE: Pure offline parsing, kopeck->RUB conversion, service-flag availability and privacy gating; no I/O.
# DEPENDS: mcp_core.kit, mcp_core.resilience; youla_connector.models_output,privacy; stdlib collections.abc,datetime,math,re,typing,urllib.parse.
# LINKS: M-YOULA-PARSER; M-YOULA; M-YOULA-PRIVACY; M-KIT; M-RESILIENCE; R-NO-FABRICATION; R-NO-PERSONAL-DATA; R-NAV-HOSTS.invariant.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# extract_item_id: Validate a bare 24-hex ObjectId or host-checked youla.ru listing URL.
# validate_city_id: Validate a 24-hex city ObjectId or empty string (all Russia).
# kopecks_to_rub: Convert positive integer kopecks to RUB float; free/0/invalid becomes None.
# parse_search_payload: Parse GraphQL catalogProductsBoard JSON into items, cursor and empty-result marker.
# parse_card_payload: Parse GET /api/v1/product/{id} JSON with condition, availability and privacy gating.
# END_MODULE_MAP

from __future__ import annotations

import datetime
import math
import re
import urllib.parse
from collections.abc import Mapping
from typing import Any, Literal

from mcp_core import resilience as R
from mcp_core.kit import page_link, url_on_hosts

from youla_connector.models_output import (
    YoulaCardResponse,
    YoulaParamOut,
    YoulaSearchItemOut,
    YoulaSellerOut,
)
from youla_connector.privacy import is_commercial_seller, public_shop_name

SITE_BASE = "https://youla.ru"
DEFAULT_ALLOWED_HOSTS: tuple[str, ...] = ("youla.ru", "www.youla.ru", "m.youla.ru")

SORT_OPTIONS: dict[str, str] = {
    "default": "DEFAULT",
    "price_asc": "PRICE_ASC",
    "price_desc": "PRICE_DESC",
    "date": "DATE_PUBLISHED_DESC",
}

_HEX24_RE = re.compile(r"^[0-9a-fA-F]{24}$")
_SHORT_PATH_RE = re.compile(r"^/p([0-9a-fA-F]{24})/?$")
# Regular listing URLs have at least /<city>/.../<slug>-<24hex> (rejects /user/<24hex> profiles).
_SLUG_PATH_RE = re.compile(r"^/[a-z0-9_-]+(?:/[a-z0-9_-]+)+-([0-9a-fA-F]{24})/?$", re.IGNORECASE)

_FREE_PRICE_MARKERS: tuple[str, ...] = ("бесплатно", "даром", "договорная", "обмен")
_SKIP_ATTR_SLUGS: frozenset[str] = frozenset({"category", "subcategory", "sostojanie_general"})


# START_BLOCK_INPUT_VALIDATION
def extract_item_id(
    raw: str,
    *,
    allowed_hosts: tuple[str, ...] = DEFAULT_ALLOWED_HOSTS,
) -> str | None:
    """Extract a 24-hex Youla listing id from a bare id or a host-checked youla.ru URL."""
    text = (raw or "").strip()
    if not text:
        return None
    if _HEX24_RE.fullmatch(text):
        return text.lower()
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
    short_m = _SHORT_PATH_RE.fullmatch(parts.path)
    if short_m:
        return short_m.group(1).lower()
    slug_m = _SLUG_PATH_RE.fullmatch(parts.path)
    if slug_m:
        return slug_m.group(1).lower()
    return None


def validate_city_id(raw: str | None) -> str | None:
    """Validate a Youla 24-hex city ObjectId; empty/None means all Russia; malformed returns None."""
    if raw is None:
        return ""
    text = raw.strip()
    if not text:
        return ""
    return text.lower() if _HEX24_RE.fullmatch(text) else None


# END_BLOCK_INPUT_VALIDATION


# START_BLOCK_MONEY_AND_TIME
def kopecks_to_rub(value: Any) -> float | None:
    """Convert Youla positive kopecks (e.g. 4500000 -> 45000.0) to RUB; 0 or invalid is None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            num = float(value)
        except OverflowError:
            return None
    else:
        return None
    if not math.isfinite(num) or num <= 0:
        return None
    return R.coerce_price(round(num / 100.0, 2))


def _is_free_label(text: Any) -> bool:
    if not isinstance(text, str) or not text.strip():
        return False
    low = text.strip().lower()
    return any(marker in low for marker in _FREE_PRICE_MARKERS)


def _https_url_or_none(raw: Any) -> str | None:
    text = R.flatten_text(raw)
    if not text:
        return None
    try:
        parts = urllib.parse.urlsplit(text)
    except ValueError:
        return None
    return text if parts.scheme == "https" and bool(parts.hostname) else None


def _epoch_to_iso(raw: Any) -> str | None:
    ts = R.coerce_int(raw)
    if ts is None or ts <= 0:
        return None
    try:
        dt = datetime.datetime.fromtimestamp(ts, tz=datetime.UTC)
    except (OSError, OverflowError, ValueError):
        return None
    return dt.isoformat().replace("+00:00", "Z")


def _epoch_to_year(raw: Any) -> str | None:
    ts = R.coerce_int(raw)
    if ts is None or ts <= 0:
        return None
    try:
        dt = datetime.datetime.fromtimestamp(ts, tz=datetime.UTC)
    except (OSError, OverflowError, ValueError):
        return None
    return str(dt.year) if 2010 <= dt.year <= 2100 else None


def _parse_search_price(price_obj: Any) -> tuple[float | None, float | None, int | None, str | None]:
    if not isinstance(price_obj, Mapping):
        return None, None, None, None
    if _is_free_label(price_obj.get("realPriceText")):
        return None, None, None, None
    real_node = price_obj.get("realPrice")
    orig_node = price_obj.get("origPrice")
    real_rub = kopecks_to_rub(real_node.get("price") if isinstance(real_node, Mapping) else real_node)
    orig_rub = kopecks_to_rub(orig_node.get("price") if isinstance(orig_node, Mapping) else orig_node)
    disc = R.coerce_int(price_obj.get("discount"))
    if disc is not None and not (1 <= disc <= 99):
        disc = None
    if disc is not None:
        if real_rub is not None and orig_rub is not None and orig_rub > real_rub:
            return real_rub, orig_rub, disc, None
        return None, None, None, f"price_conflict: orig={orig_rub} vs real={real_rub} with discount={disc}%"
    return real_rub if real_rub is not None else orig_rub, None, None, None


def _parse_card_price(data: Mapping[str, Any]) -> tuple[float | None, float | None, int | None, str | None]:
    if _is_free_label(data.get("price_text")):
        return None, None, None, None
    orig_rub = kopecks_to_rub(data.get("price"))
    discounted_rub = kopecks_to_rub(data.get("discounted_price"))
    disc = R.coerce_int(data.get("discount"))
    if disc is not None and disc > 0:
        if not (1 <= disc <= 99) or orig_rub is None or discounted_rub is None or discounted_rub >= orig_rub:
            return (
                None,
                None,
                None,
                f"price_conflict: price={orig_rub}, discounted_price={discounted_rub}, discount={disc}%",
            )
        return discounted_rub, orig_rub, disc, None
    effective = discounted_rub if discounted_rub is not None else orig_rub
    return effective, None, None, None


# END_BLOCK_MONEY_AND_TIME


# START_BLOCK_SEARCH_PARSER
def parse_search_payload(
    payload: Any,
) -> tuple[list[YoulaSearchItemOut], bool, str | None, bool, list[str]]:
    """Parse GraphQL ``catalogProductsBoard`` JSON.

    Returns ``(items, has_next_page, next_cursor, has_empty_marker, warnings)``.
    Raises ``ValueError`` if GraphQL errors are present or ``data.feed.items`` is missing.
    """
    if not isinstance(payload, Mapping):
        raise ValueError("Youla GraphQL response is not a JSON object")
    errors = payload.get("errors")
    if isinstance(errors, list) and errors:
        first_msg = R.flatten_text(errors[0].get("message") if isinstance(errors[0], Mapping) else errors[0]) or "error"
        raise ValueError(f"Youla GraphQL returned errors: {first_msg[:120]}")
    data = payload.get("data")
    feed = data.get("feed") if isinstance(data, Mapping) else None
    raw_items = feed.get("items") if isinstance(feed, Mapping) else None
    if not isinstance(raw_items, list):
        raise ValueError("Youla GraphQL payload is missing data.feed.items")

    items: list[YoulaSearchItemOut] = []
    warnings: list[str] = []
    seen_ids: set[str] = set()
    has_empty_marker = False

    for entry in raw_items:
        if not isinstance(entry, Mapping):
            continue
        if entry.get("__typename") == "EmptyResultItem":
            has_empty_marker = True
            continue
        prod = entry.get("product") or entry.get("productPromoted")
        if not isinstance(prod, Mapping):
            continue
        raw_id = R.flatten_text(prod.get("id"))
        if not raw_id or not _HEX24_RE.fullmatch(raw_id):
            warnings.append("search_item_skipped: invalid listing id")
            continue
        item_id = raw_id.lower()
        if item_id in seen_ids:
            continue
        seen_ids.add(item_id)

        price_rub, old_price_rub, disc_pct, price_warn = _parse_search_price(prod.get("price"))
        if price_warn:
            warnings.append(f"{price_warn} ({item_id})")

        raw_loc = prod.get("location")
        loc: Mapping[str, Any] = raw_loc if isinstance(raw_loc, Mapping) else {}
        raw_images = prod.get("images")
        images: list[Any] = raw_images if isinstance(raw_images, list) else []
        first_img = _https_url_or_none(images[0].get("url")) if images and isinstance(images[0], Mapping) else None
        items.append(
            YoulaSearchItemOut(
                item_id=item_id,
                title=R.flatten_text(prod.get("name")),
                price_rub=price_rub,
                old_price_rub=old_price_rub,
                discount_percent=disc_pct,
                url=page_link(prod.get("url"), SITE_BASE, DEFAULT_ALLOWED_HOSTS),
                city=R.flatten_text(loc.get("cityName") or loc.get("description")),
                distance_text=R.flatten_text(prod.get("distanceText")),
                category_id=R.coerce_int(prod.get("categoryId") or prod.get("category")),
                subcategory_id=R.coerce_int(prod.get("subcategoryId") or prod.get("subcategory")),
                delivery_available=prod["deliveryAvailable"]
                if isinstance(prod.get("deliveryAvailable"), bool)
                else None,
                payment_available=prod["paymentAvailable"] if isinstance(prod.get("paymentAvailable"), bool) else None,
                is_promoted=prod["isPromoted"] if isinstance(prod.get("isPromoted"), bool) else None,
                images=len(images),
                image_url=first_img,
            )
        )

    raw_pi = feed.get("pageInfo") if isinstance(feed, Mapping) else None
    page_info: Mapping[str, Any] = raw_pi if isinstance(raw_pi, Mapping) else {}
    has_next = bool(page_info.get("hasNextPage")) if isinstance(page_info.get("hasNextPage"), bool) else False
    cursor = R.flatten_text(page_info.get("cursor"))
    return items, has_next, cursor, has_empty_marker, warnings


# END_BLOCK_SEARCH_PARSER


# START_BLOCK_CARD_PARSER
def _parse_availability(
    data: Mapping[str, Any],
) -> tuple[Literal["active", "sold", "inactive", "unknown"], list[str]]:
    evidence: list[str] = []
    flags: dict[str, bool] = {}
    for key in ("is_published", "is_sold", "is_archived", "is_deleted", "is_blocked"):
        val = data.get(key)
        if isinstance(val, bool):
            flags[key] = val
            evidence.append(f"{key}={'true' if val else 'false'}")
    if not flags:
        return "unknown", evidence
    if flags.get("is_sold") is True:
        return "sold", evidence
    if (
        flags.get("is_deleted") is True
        or flags.get("is_blocked") is True
        or flags.get("is_archived") is True
        or flags.get("is_published") is False
    ):
        return "inactive", evidence
    if flags.get("is_published") is True:
        return "active", evidence
    return "unknown", evidence


def _parse_attributes(
    data: Mapping[str, Any],
) -> tuple[str | None, list[YoulaParamOut]]:
    attrs = data.get("attributes")
    if not isinstance(attrs, list):
        return None, []
    condition: str | None = None
    params: list[YoulaParamOut] = []
    is_vacancy = bool(R.flatten_text(data.get("salary_text")))

    for attr in attrs:
        if not isinstance(attr, Mapping):
            continue
        slug = (R.flatten_text(attr.get("slug")) or "").lower()
        values_raw = attr.get("values")
        if not isinstance(values_raw, list):
            continue
        vals = [v for item in values_raw if isinstance(item, Mapping) and (v := R.flatten_text(item.get("value")))]
        if not vals:
            continue
        joined = ", ".join(vals)
        if slug == "sostojanie_general" or ("sostojanie" in slug and condition is None):
            condition = joined
            continue
        if slug in _SKIP_ATTR_SLUGS:
            continue
        if slug == "zarplata" and not is_vacancy:
            # Youla attaches a default salary_type attribute on non-vacancy items; omit to avoid misleading output.
            continue
        if slug:
            params.append(YoulaParamOut(label=slug, value=joined))
    return condition, params[:30]


def _parse_seller(owner: Any) -> YoulaSellerOut | None:
    if not isinstance(owner, Mapping):
        return None
    rating_cnt = R.coerce_int(owner.get("rating_mark_cnt"))
    raw_mark = owner.get("rating_mark")
    rating_score = R.coerce_rating(raw_mark) if (rating_cnt is not None and rating_cnt > 0) else None
    is_verified = owner["is_verified"] if isinstance(owner.get("is_verified"), bool) else None
    return YoulaSellerOut(
        shop_name=public_shop_name(owner),
        is_shop=is_commercial_seller(owner),
        is_verified=is_verified,
        rating_score=rating_score,
        rating_count=rating_cnt,
        active_items=R.coerce_int(owner.get("prods_active_cnt")),
        sold_items=R.coerce_int(owner.get("prods_sold_cnt")),
        seller_since=_epoch_to_year(owner.get("date_registered")),
    )


def parse_card_payload(payload: Any) -> tuple[YoulaCardResponse, list[str]]:
    """Parse ``GET https://api.youla.ru/api/v1/product/{id}`` JSON into a typed card response."""
    if not isinstance(payload, Mapping):
        raise ValueError("Youla card payload is not a JSON object")
    data = payload.get("data")
    if not isinstance(data, Mapping):
        raise ValueError("Youla card payload is missing 'data' object")
    raw_id = R.flatten_text(data.get("id"))
    title = R.flatten_text(data.get("name"))
    if not raw_id or not _HEX24_RE.fullmatch(raw_id) or not title:
        raise ValueError("Youla card payload is missing valid listing id or title")

    warnings: list[str] = []
    price_rub, old_price_rub, disc_pct, price_warn = _parse_card_price(data)
    if price_warn:
        warnings.append(price_warn)

    availability, evidence = _parse_availability(data)
    condition, params = _parse_attributes(data)

    raw_loc = data.get("location")
    loc: Mapping[str, Any] = raw_loc if isinstance(raw_loc, Mapping) else {}
    # City-level location only; never expose street-level private coordinates or addresses.
    city = R.flatten_text(loc.get("description") or loc.get("cityName"))
    raw_images = data.get("images")
    images: list[Any] = raw_images if isinstance(raw_images, list) else []

    delivery_available = data["delivery_available"] if isinstance(data.get("delivery_available"), bool) else None
    payment_available = data["payment_available"] if isinstance(data.get("payment_available"), bool) else None
    can_buy = data["can_buy"] if isinstance(data.get("can_buy"), bool) else None
    safe_deal: bool | None = None
    if payment_available is True and can_buy is True:
        safe_deal = True
    elif payment_available is False or can_buy is False:
        safe_deal = False

    card = YoulaCardResponse(
        status="success",
        item_id=raw_id.lower(),
        title=title,
        price_rub=price_rub,
        old_price_rub=old_price_rub,
        discount_percent=disc_pct,
        description=R.flatten_text(data.get("description")),
        city=city,
        condition=condition,
        availability=availability,
        availability_evidence=evidence,
        delivery_available=delivery_available,
        payment_available=payment_available,
        safe_deal=safe_deal,
        views=R.coerce_int(data.get("views")),
        favorites=R.coerce_int(data.get("favorite_counter")),
        posted_at=_epoch_to_iso(data.get("date_published")),
        updated_at=_epoch_to_iso(data.get("date_updated")),
        images=len(images),
        params=params,
        seller=_parse_seller(data.get("owner")),
        url=page_link(data.get("url") or data.get("short_url"), SITE_BASE, DEFAULT_ALLOWED_HOSTS),
    )
    return card, warnings


# END_BLOCK_CARD_PARSER
