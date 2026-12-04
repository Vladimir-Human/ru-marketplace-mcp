"""Pure Price.ru payload parsers and input validators.

Every function here is pure: no network, no asyncio, no FastMCP, no disk I/O.
Price.ru aggregates multi-shop catalog models alongside standalone single-shop
offers. To protect downstream price comparisons from mistaking an unverified
"от X ₽" model minimum for a concrete retail SKU, search rows keep
``price_rub=None`` on multi-shop models (exposing ``min_price_rub``,
``max_price_rub``, ``avg_price_rub``, ``shop_count`` and ``offer_count``) and
populate ``price_rub`` only on concrete single-shop offers or on ``priceru_card``
once concrete offers from ``/v4/models/{id}/offers`` have been parsed.
"""
# START_MODULE_CONTRACT
# PURPOSE: Parse Price.ru /v4/ search, model, offer, review and page_lookup JSON payloads and validate inputs.
# SCOPE: Pure offline parsing and host-checked ID/URL validation; no I/O, no personal reviewer authors.
# DEPENDS: mcp_core.kit, mcp_core.resilience; priceru_connector.models_output; stdlib collections.abc,math,re,typing,urllib.parse.
# LINKS: M-PRICERU-PARSER; M-PRICERU; M-KIT; M-RESILIENCE; R-NO-FABRICATION; R-NO-PERSONAL-DATA; R-NAV-HOSTS.invariant.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# parse_item_input: Validate numeric model id, model:/offer: handle, or host-checked price.ru model URL.
# parse_rating_100: Convert Price.ru's 0..100 rating scale to 0..5 stars (None when unrated).
# parse_in_stock: Conservatively map upstream Russian availability labels to bool or None.
# parse_offer: Parse one concrete retail store offer with verified discount guard.
# parse_search_payload: Parse POST /v4/search JSON into honest model-range vs concrete-offer rows.
# parse_reviews: Parse GET /v4/models/{id}/reviews omitting personal author names.
# parse_model_card: Combine GET /v4/models/{id}, POST /v4/models/{id}/offers and optional reviews.
# parse_single_offer_card: Adapt GET /v4/offers/{id} into a single-offer PriceRuCardResponse.
# extract_lookup_model_id: Pull positive model_id from GET /v4/site/page_lookup JSON.
# END_MODULE_MAP

from __future__ import annotations

import math
import re
import urllib.parse
from collections.abc import Mapping
from typing import Any

from mcp_core import resilience as R
from mcp_core.kit import page_link, url_on_hosts

from priceru_connector.models_output import (
    PriceRuCardResponse,
    PriceRuOfferOut,
    PriceRuReviewOut,
    PriceRuSearchItemOut,
    PriceRuSpecOut,
)

SITE_BASE = "https://price.ru"
DEFAULT_ALLOWED_HOSTS: tuple[str, ...] = ("price.ru", "www.price.ru")

SORT_OPTIONS: dict[str, str] = {
    "popularity": "popularity",
    "relevance": "popularity",
    "price_asc": "price-asc",
    "price-asc": "price-asc",
    "price_desc": "price-desc",
    "price-desc": "price-desc",
    "discount": "discount",
    "reviews": "reviews",
    "rating": "rating",
}

_POSITIVE_ID_RE = re.compile(r"^[1-9]\d{0,12}$")
_EXPLICIT_ID_RE = re.compile(r"^(model|offer):([1-9]\d{0,12})$", re.IGNORECASE)
_SLUG_SEGMENT_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$", re.IGNORECASE)

_RESERVED_FIRST_SEGMENTS: frozenset[str] = frozenset(
    {
        "api",
        "brands",
        "cart",
        "click",
        "compare",
        "coupons",
        "favorite",
        "login",
        "search",
        "shops",
        "stats",
        "user-agreement",
        "v4",
        "vue3",
    }
)

_IN_STOCK_LABELS: frozenset[str] = frozenset({"в наличии", "есть в наличии", "в магазине", "available", "in stock"})
_OUT_OF_STOCK_LABELS: frozenset[str] = frozenset(
    {"нет в наличии", "не в наличии", "распродан", "отсутствует", "out of stock"}
)
_KNOWN_CONDITIONS: frozenset[str] = frozenset(
    {"новый", "новая", "новое", "б/у", "восстановленный", "уцененный", "уценённый", "витринный образец"}
)


# START_BLOCK_INPUT_VALIDATION
def parse_item_input(
    raw: str,
    *,
    allowed_hosts: tuple[str, ...] = DEFAULT_ALLOWED_HOSTS,
) -> tuple[str, str] | None:
    """Validate a model id, ``model:<id>``, ``offer:<id>``, or host-checked price.ru URL.

    Returns ``("model", id_str)``, ``("offer", id_str)``, ``("slug", slug_str)``,
    or ``None`` when the input is malformed, off-host, or points to a non-model route.
    """
    text = (raw or "").strip()
    if not text:
        return None
    if _POSITIVE_ID_RE.fullmatch(text):
        return ("model", text)
    explicit = _EXPLICIT_ID_RE.fullmatch(text)
    if explicit:
        return (explicit.group(1).lower(), explicit.group(2))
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
    cleaned_path = parts.path.strip("/")
    if not cleaned_path:
        return None
    segments = cleaned_path.split("/")
    if len(segments) < 2 or segments[0].lower() in _RESERVED_FIRST_SEGMENTS:
        return None
    if not all(_SLUG_SEGMENT_RE.fullmatch(seg) for seg in segments):
        return None
    return ("slug", "/".join(seg.lower() for seg in segments))


# END_BLOCK_INPUT_VALIDATION


# START_BLOCK_NORMALIZERS
def parse_rating_100(raw: Any) -> float | None:
    """Convert Price.ru's 0..100 rating integer (e.g. 98 -> 4.9) to a 0..5 star rating."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        try:
            val = float(raw)
        except OverflowError:
            return None
    elif isinstance(raw, str):
        s = raw.strip().replace(",", ".")
        try:
            val = float(s)
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(val) or val <= 0:
        return None
    if val <= 5.0:
        return R.coerce_rating(round(val, 2))
    if val <= 100.0:
        return R.coerce_rating(round(val / 20.0, 2))
    return None


def parse_in_stock(availability: str | None) -> bool | None:
    """Map explicit upstream Russian availability strings to True/False; unknown stays None."""
    if not availability:
        return None
    norm = " ".join(availability.strip().lower().split())
    if norm in _IN_STOCK_LABELS:
        return True
    if norm in _OUT_OF_STOCK_LABELS:
        return False
    return None


def _coerce_nonneg_float(raw: Any) -> float | None:
    """Parse a non-negative finite number (used for delivery cost, where 0.0 is free delivery)."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        try:
            val = float(raw)
        except OverflowError:
            return None
        return val if math.isfinite(val) and val >= 0 else None
    if isinstance(raw, str):
        s = raw.strip().replace(",", ".")
        try:
            val = float(s)
        except ValueError:
            return None
        return val if math.isfinite(val) and val >= 0 else None
    return None


def _https_url_or_none(raw: Any) -> str | None:
    text = R.flatten_text(raw)
    if not text:
        return None
    try:
        parts = urllib.parse.urlsplit(text)
    except ValueError:
        return None
    return text if parts.scheme == "https" and bool(parts.hostname) else None


def _extract_condition(raw: Mapping[str, Any]) -> str | None:
    desc_list = raw.get("modification_attributes_desc")
    if isinstance(desc_list, list):
        for entry in desc_list:
            if not isinstance(entry, Mapping):
                continue
            name = (R.flatten_text(entry.get("name")) or "").lower()
            if "состояние" in name:
                val = R.flatten_text(entry.get("value"))
                if val:
                    return val
    attrs_str = R.flatten_text(raw.get("modification_attributes"))
    if attrs_str:
        for token in attrs_str.split(","):
            cleaned = token.strip()
            if cleaned.lower() in _KNOWN_CONDITIONS:
                return cleaned
    return None


def _parse_discount(price_rub: float | None, raw_discount: Any) -> tuple[float | None, int | None, str | None]:
    if not isinstance(raw_discount, Mapping):
        return None, None, None
    before = R.coerce_price(raw_discount.get("price_before"))
    percent = R.coerce_int(raw_discount.get("percent"))
    if percent is not None and not (1 <= percent <= 99):
        percent = None
    if before is not None and price_rub is not None:
        if before > price_rub:
            return before, percent, None
        return None, None, f"discount_conflict: price_before={before} <= price={price_rub}"
    return None, None, None


def _model_page_url(slug: Any, allowed_hosts: tuple[str, ...] = DEFAULT_ALLOWED_HOSTS) -> str | None:
    text = R.flatten_text(slug)
    if not text:
        return None
    cleaned = text.strip("/")
    if not cleaned:
        return None
    return page_link(f"/{cleaned}/", SITE_BASE, allowed_hosts) or None


# END_BLOCK_NORMALIZERS


# START_BLOCK_OFFER_PARSER
def parse_offer(raw: Any) -> tuple[PriceRuOfferOut | None, list[str]]:
    """Parse one concrete store offer from Price.ru ``/v4/models/{id}/offers`` or ``/v4/offers/{id}``."""
    if not isinstance(raw, Mapping):
        return None, ["offer_invalid: non-dict entry skipped"]
    warnings: list[str] = []
    oid = R.coerce_int(raw.get("id"))
    if oid is None or oid <= 0:
        return None, ["offer_invalid: missing positive offer id"]
    price_rub = R.coerce_price(raw.get("price"))
    old_price_rub, discount_percent, disc_warn = _parse_discount(price_rub, raw.get("discount"))
    if disc_warn:
        warnings.append(f"{disc_warn} (offer:{oid})")

    shop_info = raw.get("shop_info")
    shop_name: str | None = None
    shop_site: str | None = None
    proved_merchant: bool | None = None
    merchant_rating: float | None = None
    merchant_rating_grades: int | None = None
    if isinstance(shop_info, Mapping):
        shop_name = R.flatten_text(shop_info.get("name"))
        shop_site = _https_url_or_none(shop_info.get("site"))
        if isinstance(shop_info.get("proved_merchant"), bool):
            proved_merchant = shop_info["proved_merchant"]
        merchant_rating = R.coerce_rating(shop_info.get("merchant_rating"))
        merchant_rating_grades = R.coerce_int(shop_info.get("merchant_rating_grades"))

    availability = R.flatten_text(raw.get("availability"))
    raw_delivery = raw.get("delivery")
    delivery: Mapping[str, Any] = raw_delivery if isinstance(raw_delivery, Mapping) else {}
    raw_pickup = raw.get("pickup")
    pickup: Mapping[str, Any] = raw_pickup if isinstance(raw_pickup, Mapping) else {}

    offer = PriceRuOfferOut(
        offer_id=f"offer:{oid}",
        title=R.flatten_text(raw.get("name") or raw.get("title")),
        price_rub=price_rub,
        old_price_rub=old_price_rub,
        discount_percent=discount_percent,
        shop_name=shop_name,
        shop_site=shop_site,
        proved_merchant=proved_merchant,
        merchant_rating=merchant_rating,
        merchant_rating_grades=merchant_rating_grades,
        availability=availability,
        in_stock=parse_in_stock(availability),
        condition=_extract_condition(raw),
        delivery_description=R.flatten_text(delivery.get("description")),
        delivery_cost_rub=_coerce_nonneg_float(delivery.get("cost")),
        pickup_description=R.flatten_text(pickup.get("description")),
        last_modified=R.flatten_text(raw.get("last_modified")),
    )
    return offer, warnings


# END_BLOCK_OFFER_PARSER


# START_BLOCK_SEARCH_PARSER
def _parse_search_model(raw: Mapping[str, Any]) -> PriceRuSearchItemOut | None:
    mid = R.coerce_int(raw.get("id"))
    if mid is None or mid <= 0:
        return None
    raw_pi = raw.get("price_info")
    price_info: Mapping[str, Any] = raw_pi if isinstance(raw_pi, Mapping) else {}
    min_price = R.coerce_price(price_info.get("min"))
    max_price = R.coerce_price(price_info.get("max"))
    avg_price = R.coerce_price(price_info.get("avg"))
    if max_price is not None and min_price is not None and max_price < min_price:
        max_price = None

    brand_obj = raw.get("brand")
    brand = R.flatten_text(brand_obj.get("name")) if isinstance(brand_obj, Mapping) else R.flatten_text(brand_obj)
    cat_obj = raw.get("category")
    category = R.flatten_text(cat_obj.get("name")) if isinstance(cat_obj, Mapping) else R.flatten_text(cat_obj)
    disc_max = R.coerce_int(raw.get("discount_max"))
    if disc_max is not None and not (1 <= disc_max <= 99):
        disc_max = None

    return PriceRuSearchItemOut(
        item_id=str(mid),
        item_type="model",
        title=R.flatten_text(raw.get("title") or raw.get("name")),
        brand=brand,
        category=category,
        price_rub=None,  # Multi-shop aggregated model: never masquerade min range as a concrete retail SKU price.
        min_price_rub=min_price,
        max_price_rub=max_price,
        avg_price_rub=avg_price,
        discount_max_percent=disc_max,
        shop_count=R.coerce_int(raw.get("shop_count")),
        offer_count=R.coerce_int(raw.get("offer_count")),
        shop_name=None,
        availability=None,
        in_stock=None,
        condition=None,
        rating=parse_rating_100(raw.get("rating")),
        review_count=R.coerce_int(raw.get("review_count")),
        url=_model_page_url(raw.get("slug")),
        image_url=_https_url_or_none(raw.get("image")),
    )


def _parse_search_offer(raw: Mapping[str, Any]) -> tuple[PriceRuSearchItemOut | None, list[str]]:
    offer, warnings = parse_offer(raw)
    if offer is None:
        return None, warnings
    return (
        PriceRuSearchItemOut(
            item_id=offer.offer_id,
            item_type="offer",
            title=offer.title,
            brand=None,
            category=None,
            price_rub=offer.price_rub,
            min_price_rub=offer.price_rub,
            max_price_rub=None,
            avg_price_rub=None,
            old_price_rub=offer.old_price_rub,
            discount_percent=offer.discount_percent,
            discount_max_percent=None,
            shop_count=1 if offer.shop_name else None,
            offer_count=1,
            shop_name=offer.shop_name,
            availability=offer.availability,
            in_stock=offer.in_stock,
            condition=offer.condition,
            rating=None,
            review_count=None,
            url=None,  # Standalone offers only have opaque /click?s=... ad redirects, not canonical page URLs.
            image_url=_https_url_or_none(raw.get("image")),
        ),
        warnings,
    )


def parse_search_payload(
    payload: Any,
) -> tuple[list[PriceRuSearchItemOut], int | None, list[str]]:
    """Parse Price.ru ``POST /v4/search`` JSON into typed search items, total and warnings.

    Raises ``ValueError`` if ``payload`` does not match the expected search envelope.
    """
    if not isinstance(payload, Mapping):
        raise ValueError("Price.ru search payload is not a JSON object")
    raw_items = payload.get("items")
    if not isinstance(raw_items, list):
        raise ValueError("Price.ru search payload is missing the 'items' array")
    total = R.coerce_int(payload.get("total"))
    items: list[PriceRuSearchItemOut] = []
    warnings: list[str] = []
    seen_ids: set[str] = set()

    for raw in raw_items:
        if not isinstance(raw, Mapping):
            warnings.append("search_item_skipped: non-object entry")
            continue
        item_type = (R.flatten_text(raw.get("type")) or "").lower()
        if item_type == "offer" or (not item_type and "shop_info" in raw and "price_info" not in raw):
            parsed, offer_warns = _parse_search_offer(raw)
            warnings.extend(offer_warns)
        else:
            parsed = _parse_search_model(raw)
        if parsed is None:
            warnings.append("search_item_skipped: missing id")
            continue
        if parsed.item_id in seen_ids:
            continue
        seen_ids.add(parsed.item_id)
        items.append(parsed)

    return items, total, warnings


# END_BLOCK_SEARCH_PARSER


# START_BLOCK_CARD_AND_REVIEWS
def _parse_specs(raw_specs: Any, limit: int = 30) -> list[PriceRuSpecOut]:
    if not isinstance(raw_specs, list):
        return []
    out: list[PriceRuSpecOut] = []
    for entry in raw_specs:
        if not isinstance(entry, Mapping):
            continue
        label = R.flatten_text(entry.get("title") or entry.get("name"))
        val = R.flatten_text(entry.get("value"))
        unit = R.flatten_text(entry.get("unit"))
        if not label or not val:
            continue
        full_val = f"{val} {unit}" if unit and unit not in val else val
        out.append(PriceRuSpecOut(label=label, value=full_val))
        if len(out) >= limit:
            break
    return out


def parse_reviews(payload: Any, limit: int = 10) -> list[PriceRuReviewOut]:
    """Parse ``GET /v4/models/{id}/reviews`` while omitting reviewer personal author names."""
    if not isinstance(payload, Mapping):
        return []
    raw_list = payload.get("list")
    if not isinstance(raw_list, list):
        return []
    out: list[PriceRuReviewOut] = []
    for entry in raw_list:
        if not isinstance(entry, Mapping):
            continue
        text = R.flatten_text(entry.get("review"))
        pros = R.flatten_text(entry.get("pros"))
        cons = R.flatten_text(entry.get("cons"))
        score = parse_rating_100(entry.get("score"))
        if not any((text, pros, cons, score is not None)):
            continue
        out.append(
            PriceRuReviewOut(
                score=score,
                date=R.flatten_text(entry.get("date")),
                pros=pros,
                cons=cons,
                text=text,
                likes=R.coerce_int(entry.get("likes")),
                dislikes=R.coerce_int(entry.get("dislikes")),
            )
        )
        if len(out) >= limit:
            break
    return out


def _pick_cheapest_concrete_offer(offers: list[PriceRuOfferOut]) -> PriceRuOfferOut | None:
    priced = [o for o in offers if o.price_rub is not None]
    if not priced:
        return None
    in_stock = [o for o in priced if o.in_stock is True]
    pool = in_stock or [o for o in priced if o.in_stock is not False]
    if not pool:
        return None
    return min(pool, key=lambda o: o.price_rub if o.price_rub is not None else float("inf"))


def parse_model_card(
    model_payload: Any,
    offers_payload: Any = None,
    reviews_payload: Any = None,
    *,
    region_id: int = 1,
    offers_limit: int = 10,
) -> tuple[PriceRuCardResponse, list[str]]:
    """Combine model detail, concrete shop offers and optional reviews into a card response."""
    if not isinstance(model_payload, Mapping):
        raise ValueError("Price.ru model payload is not a JSON object")
    mid = R.coerce_int(model_payload.get("id"))
    title = R.flatten_text(model_payload.get("title") or model_payload.get("name"))
    if mid is None or mid <= 0 or not title:
        raise ValueError("Price.ru model payload is missing id or title")

    warnings: list[str] = []
    raw_pi = model_payload.get("price_info")
    price_info: Mapping[str, Any] = raw_pi if isinstance(raw_pi, Mapping) else {}
    min_price = R.coerce_price(price_info.get("min"))
    max_price = R.coerce_price(price_info.get("max"))
    avg_price = R.coerce_price(price_info.get("avg"))

    parsed_offers: list[PriceRuOfferOut] = []
    if isinstance(offers_payload, Mapping):
        raw_offers = offers_payload.get("list")
        if isinstance(raw_offers, list):
            for raw_offer in raw_offers:
                offer, offer_warns = parse_offer(raw_offer)
                warnings.extend(offer_warns)
                if offer is not None:
                    parsed_offers.append(offer)
        # Reconcile range summary from offers endpoint if model lacked it
        if min_price is None:
            min_price = R.coerce_price(offers_payload.get("price_min"))
        if max_price is None:
            max_price = R.coerce_price(offers_payload.get("price_max"))

    parsed_offers.sort(key=lambda o: (o.price_rub is None, o.price_rub if o.price_rub is not None else float("inf")))
    cheapest = _pick_cheapest_concrete_offer(parsed_offers)
    shown_offers = parsed_offers[: max(1, offers_limit)]

    if cheapest is None:
        warnings.append(
            "no_concrete_offers: model price_info is an aggregator range without concrete store offers returned"
        )
    stock_flags = [o.in_stock for o in parsed_offers if o.in_stock is not None]
    in_stock: bool | None = None
    if stock_flags:
        in_stock = any(stock_flags)

    brand_obj = model_payload.get("brand")
    brand = R.flatten_text(brand_obj.get("name")) if isinstance(brand_obj, Mapping) else R.flatten_text(brand_obj)
    cat_obj = model_payload.get("category")
    category = R.flatten_text(cat_obj.get("name")) if isinstance(cat_obj, Mapping) else R.flatten_text(cat_obj)

    card = PriceRuCardResponse(
        status="success",
        item_id=str(mid),
        item_type="model",
        region_id=region_id,
        title=title,
        brand=brand,
        category=category,
        description=R.flatten_text(model_payload.get("description")),
        price_rub=cheapest.price_rub if cheapest is not None else None,
        min_price_shop=cheapest.shop_name if cheapest is not None else None,
        min_price_rub=min_price,
        max_price_rub=max_price,
        avg_price_rub=avg_price,
        shop_count=R.coerce_int(model_payload.get("shop_count")),
        offer_count=R.coerce_int(model_payload.get("offer_count")),
        in_stock=in_stock,
        condition=cheapest.condition if cheapest is not None else None,
        rating=parse_rating_100(model_payload.get("rating")),
        review_count=R.coerce_int(model_payload.get("review_count")),
        url=_model_page_url(model_payload.get("slug")),
        offers=shown_offers,
        specs=_parse_specs(model_payload.get("specifications")),
        reviews=parse_reviews(reviews_payload) if reviews_payload is not None else [],
    )
    return card, warnings


def parse_single_offer_card(payload: Any, *, region_id: int = 1) -> tuple[PriceRuCardResponse, list[str]]:
    """Adapt a standalone ``GET /v4/offers/{id}`` payload into a ``PriceRuCardResponse``."""
    offer, warnings = parse_offer(payload)
    if offer is None or not offer.title:
        raise ValueError("Price.ru offer payload is missing id or title")
    if offer.price_rub is None and offer.in_stock is not False:
        warnings.append("no_price: standalone offer returned no readable price")
    specs = _parse_specs(payload.get("params")) if isinstance(payload, Mapping) else []
    description = R.flatten_text(payload.get("description")) if isinstance(payload, Mapping) else None
    card = PriceRuCardResponse(
        status="success",
        item_id=offer.offer_id,
        item_type="offer",
        region_id=region_id,
        title=offer.title,
        description=description,
        price_rub=offer.price_rub,
        min_price_shop=offer.shop_name,
        min_price_rub=offer.price_rub,
        old_price_rub=offer.old_price_rub,
        discount_percent=offer.discount_percent,
        shop_count=1 if offer.shop_name else None,
        offer_count=1,
        in_stock=offer.in_stock,
        condition=offer.condition,
        url=None,
        offers=[offer],
        specs=specs,
    )
    return card, warnings


def extract_lookup_model_id(payload: Any) -> int | None:
    """Extract positive ``model_id`` from ``GET /v4/site/page_lookup`` JSON."""
    if not isinstance(payload, Mapping):
        return None
    page = payload.get("page")
    if not isinstance(page, Mapping):
        return None
    if (R.flatten_text(page.get("type")) or "").lower() != "model":
        return None
    context = page.get("context")
    if not isinstance(context, Mapping):
        return None
    mid = R.coerce_int(context.get("model_id"))
    return mid if mid is not None and mid > 0 else None


# END_BLOCK_CARD_AND_REVIEWS
