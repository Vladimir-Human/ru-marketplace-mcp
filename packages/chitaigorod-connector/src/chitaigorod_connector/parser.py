"""Pure parsing and validation logic for Chitai-gorod (chitai-gorod.ru) catalog payloads.

Zero network calls, zero I/O, zero async code — every function here takes raw
strings or decoded JSON structures and returns normalized dicts/primitives so
offline tests exercise the exact production parser against real captures.

Key upstream truths verified live on www.chitai-gorod.ru (2026-12-04):
- Search uses ``GET https://web-agr.chitai-gorod.ru/web/api/v2/search/product``
  returning JSON:API envelopes (``data.relationships.products.meta.pagination``
  plus product objects in ``included[]`` where ``type == "product"``).
- Product cards use ``GET https://web-agr.chitai-gorod.ru/web/api/v1/products/slug/{slug}``
  where ``slug`` ends in ``-<numeric_id>`` (both canonical slugs and synthetic
  ``book-<id>`` resolve by numeric ID, and we verify returned ``data.id``).
- ``status == "canSubscribe"`` (and other OOS statuses) means out of stock
  (``availability == 0``, ``offline == False``, «Нет в наличии в магазинах сети»)
  while the JSON retains a stale historical ``price``: ``in_stock`` MUST be
  ``False`` and ``price_rub`` / ``old_price_rub`` MUST be ``None`` (R-NO-FABRICATION).
- ``status == "offline"`` means unavailable for online shipping (``availability == 0``)
  but available for brick-and-mortar shop reservation (``offline == True``,
  ``reserve.totalShops >= 1``, ``reserve.minRetailPrice > 0``).
- ``bonusPoints`` (cashback) and ``bonusPrice`` (conditional bonus-reduced price)
  are kept in separate fields and never substituted into ``price_rub``.
- ``yearPublishing == 0`` / ``"0"`` means unspecified year -> ``None``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Parse and validate Chitai-gorod product IDs/slugs, URLs, search payloads, cards, and WAF walls offline.
# SCOPE: Pure deterministic parsing only; no httpx, asyncio, FastMCP, or filesystem I/O.
# DEPENDS: mcp_core.kit (page_link, url_on_hosts); mcp_core.resilience; stdlib html, re, urllib.parse, collections.abc, typing.
# LINKS: M-CHITAIGOROD; M-KIT; M-RESILIENCE; R-CHITAIGOROD-CONNECTOR; R-NO-FABRICATION; R-INPUT-TRUST; R-NAV-HOSTS.invariant; R-OUTPUT-PAGE-URLS.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# SITE_BASE/API_BASE/PAGE_HOSTS/FETCH_HOSTS/IMAGE_BASE: Strict host allowlist constants for chitai-gorod.ru.
# SEARCH_REQUIRED_FAMILIES: Key families checked by resilience.shape_drift_warning.
# extract_product_slug: Validate numeric IDs, <slug>-<id> slugs, or chitai-gorod.ru /product/<slug>-<id> URLs.
# product_url: Build canonical https://www.chitai-gorod.ru/product/<slug> checked against PAGE_HOSTS.
# image_url: Build safe https://content.img-gorod.ru cover image URL from relative/full image path.
# clean_markup: Strip HTML tags and entities into normalized plain text.
# parse_availability: Classify upstream status into (in_stock, is_preorder, offline_only, stock_quantity).
# resolve_prices: Compute regular price_rub, old_price_rub, discount_percent, bonus_price_rub without OOS leaks.
# parse_search_payload: Parse JSON:API search response into normalized book/product rows and pagination.
# parse_card_payload: Parse single product card JSON with identity verification and ISBN/biblio extraction.
# looks_like_challenge: Detect DDoS-Guard / WAF HTML walls in non-JSON bodies.
# END_MODULE_MAP

from __future__ import annotations

import html as html_lib
import re
import urllib.parse
from collections.abc import Mapping
from typing import Any

from mcp_core import resilience as R
from mcp_core.kit import page_link, url_on_hosts

# START_BLOCK_CONSTANTS
SITE_BASE = "https://www.chitai-gorod.ru"
API_BASE = "https://web-agr.chitai-gorod.ru"
IMAGE_BASE = "https://content.img-gorod.ru"
PAGE_HOSTS: tuple[str, ...] = ("www.chitai-gorod.ru", "chitai-gorod.ru")
FETCH_HOSTS: tuple[str, ...] = ("www.chitai-gorod.ru", "chitai-gorod.ru", "web-agr.chitai-gorod.ru")
IMAGE_HOSTS: tuple[str, ...] = ("content.img-gorod.ru",)

SEARCH_REQUIRED_FAMILIES: tuple[tuple[str, ...], ...] = (
    ("included[].attributes.id",),
    ("included[].attributes.title",),
    ("included[].attributes.price",),
)

_BARE_ID_RE = re.compile(r"^[1-9]\d{0,11}$")
_BARE_SLUG_RE = re.compile(r"^([a-z0-9][a-z0-9-]{0,180}-([1-9]\d{0,11}))$")
_PRODUCT_PATH_RE = re.compile(r"^/product/([a-z0-9][a-z0-9-]{0,180}-([1-9]\d{0,11}))/?$")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_NBSP_RE = re.compile(r"&nbsp;?", re.IGNORECASE)
_WS_RE = re.compile(r"\s+")

_IN_STOCK_STATUSES = frozenset({"canbuy", "preorder"})
_OFFLINE_STATUSES = frozenset({"offline"})
_OUT_OF_STOCK_STATUSES = frozenset({"cansubscribe", "outofstock", "soldout", "notavailable", "archive", "unavailable"})

_CHALLENGE_MARKERS: tuple[str, ...] = (
    "ddos-guard",
    "checking your browser",
    "cf-browser-verification",
    "cf-challenge",
    "smartcaptcha",
    "qrator",
    "servicepipe",
    "just a moment",
    "captcha-container",
    "enable javascript and cookies to continue",
)

_MAX_SPECS = 60
_MAX_DESCRIPTION_CHARS = 2_000
# END_BLOCK_CONSTANTS


# START_BLOCK_INPUT_AND_LINKS
def extract_product_slug(product_id_or_url: str) -> tuple[str, str] | None:
    """Extract ``(slug, numeric_id)`` from a bare ID, slug, or chitai-gorod.ru product URL.

    Rejects foreign hosts, fetch-only API hosts, malformed authorities, path traversal,
    leading-zero IDs, and non-product paths. Bare numeric IDs map to ``("book-<id>", "<id>")``,
    verified live against ``/web/api/v1/products/slug/book-<id>``.
    """
    if not isinstance(product_id_or_url, str):
        return None
    raw = product_id_or_url.strip()
    if not raw:
        return None

    if _BARE_ID_RE.fullmatch(raw):
        return f"book-{raw}", raw

    lower_raw = raw.lower()
    bare_slug = _BARE_SLUG_RE.fullmatch(lower_raw)
    if bare_slug:
        return bare_slug.group(1), bare_slug.group(2)

    if not url_on_hosts(raw, PAGE_HOSTS, allow_schemeless=True):
        return None

    try:
        parts = urllib.parse.urlsplit(raw)
        if not parts.scheme and "//" not in raw:
            parts = urllib.parse.urlsplit("https://" + raw)
    except ValueError:
        return None

    match = _PRODUCT_PATH_RE.fullmatch(parts.path.lower())
    if not match:
        return None
    return match.group(1), match.group(2)


def _extract_slug_from_upstream_url(raw_url: object, product_id: str) -> str:
    if isinstance(raw_url, str):
        cleaned = raw_url.strip().lstrip("/")
        if cleaned.startswith("product/"):
            cleaned = cleaned[len("product/") :]
        cleaned = cleaned.strip("/").lower()
        if _BARE_SLUG_RE.fullmatch(cleaned):
            return cleaned
    if _BARE_ID_RE.fullmatch(product_id):
        return f"book-{product_id}"
    return ""


def product_url(slug: str) -> str:
    """Build a canonical product URL confined to ``PAGE_HOSTS`` (R-OUTPUT-PAGE-URLS)."""
    cleaned = (slug or "").strip().lower()
    if not _BARE_SLUG_RE.fullmatch(cleaned):
        return ""
    return page_link(f"/product/{cleaned}", SITE_BASE, PAGE_HOSTS)


def image_url(raw_picture: object) -> str:
    """Build a safe ``https://content.img-gorod.ru/...`` cover image URL."""
    if not isinstance(raw_picture, str):
        return ""
    cleaned = raw_picture.strip()
    if not cleaned or "\\" in cleaned:
        return ""
    if cleaned.startswith("https://"):
        return cleaned if url_on_hosts(cleaned, IMAGE_HOSTS) else ""
    if cleaned.startswith("//"):
        return ""
    rel = "/" + cleaned.lstrip("/")
    return page_link(rel, IMAGE_BASE, IMAGE_HOSTS)


def clean_markup(value: object) -> str:
    """Strip inline HTML tags and entities into normalized plain text."""
    if not isinstance(value, str) or not value.strip():
        return ""
    text = _NBSP_RE.sub(" ", value)
    text = _HTML_TAG_RE.sub(" ", text)
    text = html_lib.unescape(text)
    return _WS_RE.sub(" ", text).strip()


def _clean_text(value: object) -> str:
    text = R.flatten_text(value)
    return clean_markup(text) if text else ""


# END_BLOCK_INPUT_AND_LINKS


# START_BLOCK_PRICE_STOCK_RATING
def parse_availability(
    raw_status: object,
    raw_quantity: object,
    *,
    raw_offline: object = None,
    offline_shop_count: int | None = None,
) -> tuple[str, bool | None, bool, bool, int | None]:
    """Normalize upstream stock status into ``(status, in_stock, is_preorder, offline_only, qty)``."""
    status = raw_status.strip() if isinstance(raw_status, str) else ""
    lower = status.lower()

    qty = R.coerce_int(raw_quantity)
    if qty is not None and qty < 0:
        qty = None

    if lower in _OUT_OF_STOCK_STATUSES:
        return status, False, False, False, qty
    if lower == "preorder":
        return status, True, True, False, qty
    if lower in _IN_STOCK_STATUSES:
        return status, True, False, False, qty
    if lower in _OFFLINE_STATUSES:
        # Brick-and-mortar only: if reserve explicitly reports 0 shops (or offline=False), mark OOS.
        if raw_offline is False or (offline_shop_count is not None and offline_shop_count <= 0):
            return status, False, False, True, qty
        return status, True, False, True, qty
    return status, None, False, False, qty


def _is_nonempty_unparsed(raw_value: object, parsed: float | None) -> bool:
    if parsed is not None or raw_value is None or isinstance(raw_value, bool):
        return False
    if isinstance(raw_value, (int, float)):
        return raw_value != 0
    if isinstance(raw_value, str):
        stripped = raw_value.strip()
        return bool(stripped) and stripped not in {"0", "0.0", "0,0", "0.00"}
    return True


# START_CONTRACT: resolve_prices
# PURPOSE: Derive regular price_rub, struck old_price_rub, discount_percent, and separate bonus_price_rub without OOS leaks.
# INPUTS: Raw upstream mapping and parsed in_stock verdict.
# OUTPUTS: (price_rub, old_price_rub, discount_percent, bonus_price_rub, warnings).
# SIDE_EFFECTS: None (pure function).
# END_CONTRACT: resolve_prices
def resolve_prices(
    raw: Mapping[str, Any],
    *,
    in_stock: bool | None,
) -> tuple[float | None, float | None, int | None, float | None, list[str]]:
    """Resolve regular and conditional prices using ``mcp_core.resilience.coerce_price``.

    Out-of-stock items (``in_stock is False``) ALWAYS return ``(None, None, None, None, [])``
    because Chitai-gorod retains stale historical ``price`` values on ``canSubscribe`` listings.
    ``bonusPrice`` is kept strictly separate from ``price_rub``.
    """
    if in_stock is False:
        return None, None, None, None, []

    raw_price = raw.get("price")
    raw_old = raw.get("oldPrice")
    raw_bonus_price = raw.get("bonusPrice")

    price_rub = R.coerce_price(raw_price)
    old_candidate = R.coerce_price(raw_old)
    bonus_candidate = R.coerce_price(raw_bonus_price)

    warnings: list[str] = []
    if _is_nonempty_unparsed(raw_price, price_rub):
        warnings.append(f"price_unparseable: raw price {raw_price!r} refused")
    if _is_nonempty_unparsed(raw_old, old_candidate):
        warnings.append(f"price_unparseable: raw oldPrice {raw_old!r} refused")

    old_price_rub = (
        old_candidate if (price_rub is not None and old_candidate is not None and old_candidate > price_rub) else None
    )
    discount_percent: int | None = None
    if price_rub is not None and old_price_rub is not None and old_price_rub > price_rub:
        pct = round((1.0 - price_rub / old_price_rub) * 100)
        discount_percent = pct if pct > 0 else None

    bonus_price_rub = (
        bonus_candidate
        if (price_rub is not None and bonus_candidate is not None and bonus_candidate < price_rub)
        else None
    )
    return price_rub, old_price_rub, discount_percent, bonus_price_rub, warnings


def parse_rating_block(raw_rating: object) -> tuple[float | None, int | None, int | None]:
    """Normalize upstream ``rating`` object ``{count, reviews, votes}``; unrated items yield ``None``."""
    if not isinstance(raw_rating, Mapping):
        return None, None, None
    reviews = R.coerce_int(raw_rating.get("reviews"))
    if reviews is not None and reviews < 0:
        reviews = None
    votes = R.coerce_int(raw_rating.get("votes"))
    if votes is not None and votes < 0:
        votes = None
    if votes == 0 and (reviews is None or reviews == 0):
        return None, reviews, votes
    score = R.coerce_rating(raw_rating.get("count"))
    if score is None or score <= 0:
        score = None
    return score, reviews, votes


def _parse_positive_int(raw: object, *, min_val: int = 1, max_val: int | None = None) -> int | None:
    val = R.coerce_int(raw)
    if val is None or val < min_val:
        return None
    if max_val is not None and val > max_val:
        return None
    return val


# END_BLOCK_PRICE_STOCK_RATING


# START_BLOCK_BOOK_METADATA
def _extract_authors(raw_authors: object) -> list[str]:
    if not isinstance(raw_authors, list):
        return []
    out: list[str] = []
    for entry in raw_authors:
        if not isinstance(entry, Mapping):
            continue
        parts = [
            _clean_text(entry.get("firstName")),
            _clean_text(entry.get("middleName")),
            _clean_text(entry.get("lastName")),
        ]
        full = " ".join(part for part in parts if part).strip()
        if full and full not in out:
            out.append(full)
    return out


def _extract_isbn(raw: Mapping[str, Any]) -> list[str]:
    out: list[str] = []
    raw_isbn = raw.get("isbn")
    if isinstance(raw_isbn, list):
        for item in raw_isbn:
            text = _clean_text(item)
            if text and text not in out:
                out.append(text)
    elif isinstance(raw_isbn, str) and raw_isbn.strip():
        out.append(raw_isbn.strip())
    if out:
        return out
    chars = raw.get("characteristics")
    if isinstance(chars, list):
        for entry in chars:
            if not isinstance(entry, Mapping) or entry.get("itemprop") != "isbn":
                continue
            for item in entry.get("items") or []:
                if isinstance(item, Mapping):
                    text = _clean_text(item.get("value"))
                    if text and text not in out:
                        out.append(text)
    return out


def _extract_series(raw: Mapping[str, Any]) -> str:
    pub_series = raw.get("publisherSeries")
    if isinstance(pub_series, Mapping):
        title = _clean_text(pub_series.get("title"))
        if title:
            return title
    series_list = raw.get("series")
    if isinstance(series_list, list):
        for item in series_list:
            if isinstance(item, Mapping):
                title = _clean_text(item.get("title"))
                if title:
                    return title
    return ""


def _extract_category_path(raw: Mapping[str, Any]) -> list[str]:
    chain = raw.get("categoryChain")
    if isinstance(chain, list):
        out = [_clean_text(x) for x in chain]
        filtered = [x for x in out if x]
        if filtered:
            return filtered
    crumbs = raw.get("breadcrumbs")
    if isinstance(crumbs, list):
        out = [_clean_text(x.get("title")) for x in crumbs if isinstance(x, Mapping)]
        return [x for x in out if x]
    return []


def _extract_specs(raw: Mapping[str, Any]) -> list[dict[str, str]]:
    chars = raw.get("characteristics")
    if not isinstance(chars, list):
        return []
    specs: list[dict[str, str]] = []
    for entry in chars:
        if len(specs) >= _MAX_SPECS:
            break
        if not isinstance(entry, Mapping):
            continue
        label = _clean_text(entry.get("title"))
        items = entry.get("items")
        if not label or not isinstance(items, list):
            continue
        vals = [_clean_text(item.get("value")) for item in items if isinstance(item, Mapping)]
        joined = ", ".join(v for v in vals if v)
        if joined:
            specs.append({"label": label, "value": joined})
    return specs


def _extract_reserve(raw: Mapping[str, Any]) -> tuple[float | None, int | None]:
    reserve = raw.get("reserve")
    if not isinstance(reserve, Mapping):
        return None, None
    shop_count = _parse_positive_int(reserve.get("totalShops"), min_val=1)
    min_price = R.coerce_price(reserve.get("minRetailPrice")) if shop_count is not None else None
    return min_price, shop_count


# END_BLOCK_BOOK_METADATA


# START_BLOCK_PAYLOAD_PARSERS
def parse_product_row(raw: Any) -> tuple[dict[str, Any], list[str]]:
    """Normalize one Chitai-gorod product object from search ``included[].attributes``."""
    if not isinstance(raw, Mapping):
        raise ValueError(f"expected product object, got {type(raw).__name__}")

    raw_id = R.coerce_int(raw.get("id"))
    product_id = str(raw_id) if raw_id is not None and raw_id > 0 else ""
    slug = _extract_slug_from_upstream_url(raw.get("url"), product_id)
    title = _clean_text(raw.get("title"))

    offline_min_price, offline_shop_count = _extract_reserve(raw)
    status, in_stock, is_preorder, offline_only, stock_qty = parse_availability(
        raw.get("status"),
        raw.get("quantity") if "quantity" in raw else raw.get("availability"),
        raw_offline=raw.get("offline"),
        offline_shop_count=offline_shop_count,
    )
    price_rub, old_price_rub, discount_percent, bonus_price_rub, price_warnings = resolve_prices(
        raw,
        in_stock=in_stock,
    )
    rating, review_count, vote_count = parse_rating_block(raw.get("rating"))

    is_book = raw.get("isBook") if isinstance(raw.get("isBook"), bool) else None
    binding = _clean_text(raw.get("binding")) or _clean_text(raw.get("cover"))

    row = {
        "product_id": product_id,
        "slug": slug,
        "title": title,
        "authors": _extract_authors(raw.get("authors")),
        "publisher": _clean_text(raw.get("publisher")),
        "series": _extract_series(raw),
        "binding": binding,
        "pages": _parse_positive_int(raw.get("pages"), min_val=1),
        "year_publishing": _parse_positive_int(raw.get("yearPublishing"), min_val=1800, max_val=2100),
        "is_book": is_book,
        "price_rub": price_rub,
        "old_price_rub": old_price_rub,
        "discount_percent": discount_percent,
        "bonus_price_rub": bonus_price_rub,
        "offline_min_price_rub": offline_min_price if in_stock is not False else None,
        "offline_shop_count": offline_shop_count if in_stock is not False else None,
        "availability_status": status,
        "in_stock": in_stock,
        "is_preorder": is_preorder,
        "offline_only": offline_only,
        "stock_quantity": stock_qty,
        "rating": rating,
        "review_count": review_count,
        "vote_count": vote_count,
        "category_path": _extract_category_path(raw),
        "url": product_url(slug),
        "image": image_url(raw.get("picture") or raw.get("originalPicture")),
    }
    return row, price_warnings


# START_CONTRACT: parse_search_payload
# PURPOSE: Parse JSON:API search response from web-agr.chitai-gorod.ru/web/api/v2/search/product.
# INPUTS: Decoded JSON object from Chitai-gorod search endpoint.
# OUTPUTS: Dict with items, total_available, total_pages, and parser_warnings.
# SIDE_EFFECTS: Raises ValueError on structural drift (missing data/included or empty broken rows).
# END_CONTRACT: parse_search_payload
def parse_search_payload(payload: Any) -> dict[str, Any]:
    """Parse ``GET /web/api/v2/search/product`` JSON:API response."""
    if not isinstance(payload, Mapping):
        raise ValueError(f"search payload must be a JSON object, got {type(payload).__name__}")
    data = payload.get("data")
    included = payload.get("included")
    if not isinstance(data, Mapping) or not isinstance(included, list):
        raise ValueError("search payload is missing required 'data' object or 'included' list")

    relationships = data.get("relationships")
    if not isinstance(relationships, Mapping) or not isinstance(relationships.get("products"), Mapping):
        raise ValueError("search payload is missing required 'data.relationships.products'")

    products_rel = relationships["products"]
    rel_data = products_rel.get("data")
    ordered_ids: list[str] = []
    if isinstance(rel_data, list):
        for ref in rel_data:
            if isinstance(ref, Mapping) and ref.get("id") is not None:
                ordered_ids.append(str(ref["id"]))

    product_by_id: dict[str, Mapping[str, Any]] = {}
    ordered_fallback: list[Mapping[str, Any]] = []
    for entry in included:
        if not isinstance(entry, Mapping) or entry.get("type") != "product":
            continue
        attrs = entry.get("attributes")
        if not isinstance(attrs, Mapping):
            continue
        eid = str(entry.get("id") or attrs.get("id") or "")
        if eid:
            product_by_id[eid] = attrs
        ordered_fallback.append(attrs)

    raw_products: list[Mapping[str, Any]] = []
    if ordered_ids:
        for pid in ordered_ids:
            if pid in product_by_id:
                raw_products.append(product_by_id[pid])
    else:
        raw_products = ordered_fallback

    items: list[dict[str, Any]] = []
    parser_warnings: list[str] = []
    for attrs in raw_products:
        row, row_warnings = parse_product_row(attrs)
        items.append(row)
        parser_warnings.extend(row_warnings)

    if ordered_ids and not items:
        raise ValueError("search relationships referenced products missing from included[]")
    if items and all(not (item["product_id"] or item["title"]) for item in items):
        raise ValueError("search product entries carry neither product_id nor title")

    pagination: Mapping[str, Any] = {}
    rel_meta = products_rel.get("meta")
    if isinstance(rel_meta, Mapping) and isinstance(rel_meta.get("pagination"), Mapping):
        pagination = rel_meta["pagination"]
    total_available = R.coerce_int(pagination.get("total"))
    if total_available is not None and total_available < 0:
        total_available = None
    total_pages = R.coerce_int(pagination.get("total_pages"))
    if total_pages is not None and total_pages < 0:
        total_pages = None

    return {
        "items": items,
        "total_available": total_available,
        "total_pages": total_pages,
        "parser_warnings": parser_warnings,
    }


# START_CONTRACT: parse_card_payload
# PURPOSE: Parse GET /web/api/v1/products/slug/{slug} JSON and verify requested product identity.
# INPUTS: Decoded JSON object and validated numeric expected_id.
# OUTPUTS: Dict with normalized bibliographic fields, pricing, stock, and parser_warnings.
# SIDE_EFFECTS: Raises ValueError on structural drift or product_id mismatch.
# END_CONTRACT: parse_card_payload
def parse_card_payload(payload: Any, *, expected_id: str) -> dict[str, Any]:
    """Parse ``GET /web/api/v1/products/slug/{slug}`` JSON response."""
    if not isinstance(payload, Mapping):
        raise ValueError(f"card payload must be a JSON object, got {type(payload).__name__}")
    raw = payload.get("data")
    if not isinstance(raw, Mapping):
        raise ValueError("card payload is missing required 'data' object")

    row, price_warnings = parse_product_row(raw)
    if not row["product_id"]:
        raise ValueError("card payload carries no valid numeric product id")
    if row["product_id"] != expected_id:
        raise ValueError(f"card id mismatch: requested {expected_id}, got {row['product_id']}")
    if not row["title"]:
        raise ValueError(f"card payload for id={expected_id} carries no product title")

    description = clean_markup(raw.get("description"))
    if len(description) > _MAX_DESCRIPTION_CHARS:
        description = description[: _MAX_DESCRIPTION_CHARS - 3].rstrip() + "..."

    row.update(
        {
            "isbn": _extract_isbn(raw),
            "publisher_brand": _clean_text(raw.get("publisherBrand")),
            "age_restriction": _clean_text(raw.get("ageRestrictions")),
            "weight_g": _parse_positive_int(raw.get("weight"), min_val=1),
            "size": _clean_text(raw.get("size")),
            "bonus_points": _parse_positive_int(raw.get("bonusPoints"), min_val=1),
            "description": description,
            "specs": _extract_specs(raw),
            "parser_warnings": price_warnings,
        }
    )
    return row


def looks_like_challenge(body: str) -> bool:
    """True when a non-JSON response looks like a DDoS-Guard or WAF challenge wall."""
    if not isinstance(body, str) or not body.strip():
        return False
    lower = body[:16_000].lower()
    return any(marker in lower for marker in _CHALLENGE_MARKERS)


# END_BLOCK_PAYLOAD_PARSERS
