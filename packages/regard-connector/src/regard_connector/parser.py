"""Pure parsing and validation logic for Regard (regard.ru) catalog payloads.

Zero network calls, zero I/O, zero async code — every function here takes raw
strings or decoded JSON structures and returns normalized dicts/primitives so
offline tests exercise the exact production parser against real captures.

Key upstream truths verified live on www.regard.ru (2026-12-03):
- ``show_flag == 1`` means in stock; ``show_flag == 0`` means out of stock
  (the storefront renders «Нет в наличии» with NO displayed price and returns
  HTTP 410 on the product card while still shipping a stale ``price`` in JSON).
  Therefore ``show_flag == 0`` ALWAYS yields ``in_stock=False`` and
  ``price_rub=None`` (R-NO-FABRICATION).
- Active promotions set ``discounted_price`` below ``price`` (``promotion_type:
  "crossed_out_price"``): the storefront strikes through ``price`` and displays
  ``discounted_price`` as the current ruble price for every buyer.
- Zero-review products carry ``reviews_count=0, reviews_stars=0``: an unrated
  item has ``rating=None``, never a 0-star rating.
- ``bonus`` (loyalty points) and ``min_price_our`` (delivery cost) are never
  prices and are ignored by price resolution.
"""
# START_MODULE_CONTRACT
# PURPOSE: Parse and validate Regard product IDs, URLs, search listings, cards, and challenge pages purely offline.
# SCOPE: Pure deterministic parsing only; no httpx, asyncio, FastMCP, or filesystem I/O.
# DEPENDS: mcp_core.kit (host_checked_id, page_link); mcp_core.resilience; stdlib html, re, collections.abc, typing.
# LINKS: M-REGARD; M-KIT; M-RESILIENCE; R-REGARD-CONNECTOR; R-NO-FABRICATION; R-INPUT-TRUST; R-NAV-HOSTS.invariant; R-OUTPUT-PAGE-URLS.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# SITE_BASE/PAGE_HOSTS/FETCH_HOSTS: Strict host allowlist constants for regard.ru.
# SEARCH_REQUIRED_FAMILIES: Key families checked by resilience.shape_drift_warning.
# extract_product_id: Validate bare numeric IDs or regard.ru /product/<id> URLs strictly by host and shape.
# product_url: Build a canonical https://www.regard.ru/product/<id>[/<slug>] link checked against PAGE_HOSTS.
# image_url: Build a safe www.regard.ru product image URL from numeric upstream photo ids.
# clean_markup: Strip <noindex>/HTML tags and malformed &nbsp entities into plain text.
# parse_in_stock: Map upstream show_flag (1 -> True, 0 -> False, else None).
# resolve_prices: Compute everyday price_rub, old_price_rub, discount_percent without fabricating on OOS/decoys.
# parse_rating: Normalize 1..5 rating while mapping unrated 0-review rows to None.
# parse_product_row: Normalize one upstream good object from search or card responses.
# parse_search_payload: Parse POST /api/site/goods/list JSON envelope into items and pagination metadata.
# parse_card_payload: Parse GET /api/site/goods/<id> JSON envelope (200 and 410) with identity verification.
# looks_like_challenge: Detect anti-bot HTML walls in non-JSON bodies so blocks are not misclassified as drift.
# END_MODULE_MAP

from __future__ import annotations

import html as html_lib
import re
from collections.abc import Mapping
from typing import Any

from mcp_core import resilience as R
from mcp_core.kit import host_checked_id, page_link

# START_BLOCK_CONSTANTS
SITE_BASE = "https://www.regard.ru"
PAGE_HOSTS: tuple[str, ...] = ("www.regard.ru", "regard.ru")
FETCH_HOSTS: tuple[str, ...] = ("www.regard.ru", "regard.ru")

SEARCH_REQUIRED_FAMILIES: tuple[tuple[str, ...], ...] = (
    ("data[].id",),
    ("data[].title", "data[].full_title"),
    ("data[].price", "data[].discounted_price"),
)

_BARE_ID_RE = re.compile(r"^[1-9]\d{0,11}$")
_PRODUCT_PATH_RE = re.compile(r"^/product/([1-9]\d{0,11})(?:/[a-zA-Z0-9_-]{1,200})?/?$")
_SEO_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,180}$")
_PHOTO_ID_RE = re.compile(r"^/?([1-9]\d{0,11})$")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_NBSP_RE = re.compile(r"&nbsp;?", re.IGNORECASE)
_WS_RE = re.compile(r"\s+")

_CHALLENGE_MARKERS: tuple[str, ...] = (
    "ddos-guard",
    "checking your browser",
    "cf-browser-verification",
    "cf-challenge",
    "smartcaptcha",
    "qrator",
    "just a moment",
    "captcha-container",
    "enable javascript and cookies to continue",
)

_MAX_SPECS = 80
_MAX_DESCRIPTION_CHARS = 2_000
_MAX_BADGES = 12
# END_BLOCK_CONSTANTS


# START_BLOCK_INPUT_AND_LINKS
def extract_product_id(product_id_or_url: str) -> str | None:
    """Extract a validated numeric Regard product id from a bare id or regard.ru URL.

    Rejects foreign hosts, malformed authorities, path traversal, non-numeric ids,
    and URLs whose path does not match ``/product/<digits>[/<slug>]``.
    """
    if not isinstance(product_id_or_url, str):
        return None
    return host_checked_id(
        product_id_or_url,
        hosts=PAGE_HOSTS,
        path_re=_PRODUCT_PATH_RE,
        bare_re=_BARE_ID_RE,
    )


def product_url(product_id: str, seo_url: object = None) -> str:
    """Build a canonical product URL confined to ``PAGE_HOSTS`` (R-OUTPUT-PAGE-URLS)."""
    pid = (product_id or "").strip()
    if not _BARE_ID_RE.fullmatch(pid):
        return ""
    slug = seo_url.strip().strip("/") if isinstance(seo_url, str) else ""
    rel = f"/product/{pid}/{slug}" if slug and _SEO_SLUG_RE.fullmatch(slug) else f"/product/{pid}"
    return page_link(rel, SITE_BASE, PAGE_HOSTS)


def image_url(raw_photo: object, raw_photos: object = None) -> str:
    """Build a safe www.regard.ru preview image URL from numeric photo ids only."""
    candidates: list[object] = []
    if isinstance(raw_photos, Mapping):
        urls = raw_photos.get("urls")
        if isinstance(urls, list):
            candidates.extend(urls[:3])
    candidates.append(raw_photo)
    for item in candidates:
        if isinstance(item, int) and not isinstance(item, bool) and item > 0:
            pid = str(item)
        elif isinstance(item, str):
            match = _PHOTO_ID_RE.fullmatch(item.strip())
            if not match:
                continue
            pid = match.group(1)
        else:
            continue
        return page_link(f"/api/site/cacheimg/goods/{pid}/320", SITE_BASE, PAGE_HOSTS)
    return ""


def clean_markup(value: object) -> str:
    """Strip inline HTML/noindex tags and malformed ``&nbsp`` entities into clean text."""
    if not isinstance(value, str) or not value.strip():
        return ""
    text = _NBSP_RE.sub(" ", value)
    text = _HTML_TAG_RE.sub(" ", text)
    text = html_lib.unescape(text)
    return _WS_RE.sub(" ", text).strip()


# END_BLOCK_INPUT_AND_LINKS


# START_BLOCK_PRICE_STOCK_RATING
def parse_in_stock(raw_show_flag: object) -> bool | None:
    """Map Regard's ``show_flag`` to stock truth (1 -> True, 0 -> False, else None)."""
    if isinstance(raw_show_flag, bool) or raw_show_flag is None:
        return None
    if isinstance(raw_show_flag, int):
        if raw_show_flag == 1:
            return True
        if raw_show_flag == 0:
            return False
        return None
    if isinstance(raw_show_flag, str):
        stripped = raw_show_flag.strip()
        if stripped == "1":
            return True
        if stripped == "0":
            return False
    return None


def _is_nonempty_unparsed(raw_value: object, parsed: float | None) -> bool:
    """True when upstream supplied a non-zero/non-empty value that ``coerce_price`` refused."""
    if parsed is not None or raw_value is None or isinstance(raw_value, bool):
        return False
    if isinstance(raw_value, (int, float)):
        # 0 is Regard's sentinel for "no old price" (observed live on price_old=0).
        return raw_value != 0
    if isinstance(raw_value, str):
        stripped = raw_value.strip()
        return bool(stripped) and stripped not in {"0", "0.0", "0,0", "0.00"}
    return True


# START_CONTRACT: resolve_prices
# PURPOSE: Derive verified ruble price, struck old price, and discount percent without fabricating unavailable prices.
# INPUTS: Raw upstream product mapping and parsed in_stock verdict.
# OUTPUTS: (price_rub, old_price_rub, discount_percent, refused_price_warnings).
# SIDE_EFFECTS: None (pure function).
# END_CONTRACT: resolve_prices
def resolve_prices(
    raw: Mapping[str, Any],
    *,
    in_stock: bool | None,
) -> tuple[float | None, float | None, int | None, list[str]]:
    """Resolve current and reference prices using ``mcp_core.resilience.coerce_price``.

    Out-of-stock items (``in_stock is False``) ALWAYS return ``(None, None, None, [])``
    because www.regard.ru displays «Нет в наличии» with no price on screen even when
    the JSON retains an archived historical ``price``.
    """
    if in_stock is False:
        return None, None, None, []

    raw_base = raw.get("price")
    raw_disc = raw.get("discounted_price")
    raw_old = raw.get("price_old")

    base_price = R.coerce_price(raw_base)
    disc_price = R.coerce_price(raw_disc)
    old_candidate = R.coerce_price(raw_old)

    warnings: list[str] = []
    if _is_nonempty_unparsed(raw_base, base_price):
        warnings.append(f"price_unparseable: raw price {raw_base!r} refused")
    if _is_nonempty_unparsed(raw_disc, disc_price):
        warnings.append(f"price_unparseable: raw discounted_price {raw_disc!r} refused")
    if _is_nonempty_unparsed(raw_old, old_candidate):
        warnings.append(f"price_unparseable: raw price_old {raw_old!r} refused")

    price_rub: float | None
    old_price_rub: float | None
    if disc_price is not None:
        if base_price is None:
            price_rub = disc_price
            old_price_rub = old_candidate if (old_candidate is not None and old_candidate > disc_price) else None
        elif disc_price < base_price:
            price_rub = disc_price
            old_price_rub = base_price
        elif disc_price == base_price:
            price_rub = disc_price
            old_price_rub = old_candidate if (old_candidate is not None and old_candidate > disc_price) else None
        else:
            # Contradictory promo where discounted_price exceeds base price: never invert or fabricate.
            price_rub = base_price
            old_price_rub = None
            warnings.append(f"price_conflict: discounted_price={disc_price} exceeds base price={base_price}")
    else:
        price_rub = base_price
        old_price_rub = (
            old_candidate
            if (old_candidate is not None and price_rub is not None and old_candidate > price_rub)
            else None
        )

    discount_percent: int | None = None
    if price_rub is not None and old_price_rub is not None and old_price_rub > price_rub:
        pct = round((1.0 - price_rub / old_price_rub) * 100)
        discount_percent = pct if pct > 0 else None

    return price_rub, old_price_rub, discount_percent, warnings


def parse_rating(raw_stars: object, review_count: int | None) -> float | None:
    """Normalize average rating (1..5), returning None when unrated (0 reviews or 0 stars)."""
    if review_count == 0:
        return None
    rating = R.coerce_rating(raw_stars)
    if rating is None or rating <= 0:
        return None
    return rating


# END_BLOCK_PRICE_STOCK_RATING


# START_BLOCK_PAYLOAD_PARSERS
def _clean_text_field(value: object) -> str:
    text = R.flatten_text(value)
    return clean_markup(text) if text else ""


def parse_product_row(raw: Any) -> tuple[dict[str, Any], list[str]]:
    """Normalize one Regard good object from either search or product detail JSON."""
    if not isinstance(raw, Mapping):
        raise ValueError(f"expected product object, got {type(raw).__name__}")

    raw_id = R.coerce_int(raw.get("id"))
    product_id = str(raw_id) if raw_id is not None and raw_id > 0 else ""

    title = _clean_text_field(raw.get("full_title")) or _clean_text_field(raw.get("title"))
    brand = _clean_text_field(raw.get("vendor"))
    mpn = _clean_text_field(raw.get("vendorcode"))
    in_stock = parse_in_stock(raw.get("show_flag"))
    price_rub, old_price_rub, discount_percent, price_warnings = resolve_prices(raw, in_stock=in_stock)

    review_count = R.coerce_int(raw.get("reviews_count"))
    if review_count is not None and review_count < 0:
        review_count = None
    rating = parse_rating(raw.get("reviews_stars"), review_count)

    preorder_raw = raw.get("preorder")
    is_preorder = bool(preorder_raw) if isinstance(preorder_raw, (bool, int)) else False
    markdown_raw = raw.get("markdown")
    is_markdown = bool(markdown_raw) if isinstance(markdown_raw, (bool, int)) else False

    row = {
        "product_id": product_id,
        "title": title,
        "brand": brand,
        "mpn": mpn,
        "price_rub": price_rub,
        "old_price_rub": old_price_rub,
        "discount_percent": discount_percent,
        "rating": rating,
        "review_count": review_count,
        "in_stock": in_stock,
        "is_preorder": is_preorder,
        "is_markdown": is_markdown,
        "brief": clean_markup(raw.get("brief")),
        "url": product_url(product_id, raw.get("seo_url")),
        "image": image_url(raw.get("photo"), raw.get("photos")),
    }
    return row, price_warnings


# START_CONTRACT: parse_search_payload
# PURPOSE: Parse POST /api/site/goods/list JSON into normalized items, totals, and parser diagnostics.
# INPUTS: Decoded JSON object from Regard goods/list endpoint.
# OUTPUTS: Dict with items, total_available, inaccurate, search_step, and parser_warnings.
# SIDE_EFFECTS: Raises ValueError on structural drift (non-dict envelope, non-list data, or all rows empty).
# END_CONTRACT: parse_search_payload
def parse_search_payload(payload: Any) -> dict[str, Any]:
    """Parse ``POST /api/site/goods/list`` JSON response."""
    if not isinstance(payload, Mapping):
        raise ValueError(f"search payload must be a JSON object, got {type(payload).__name__}")
    raw_items = payload.get("data")
    if not isinstance(raw_items, list):
        raise ValueError("search payload is missing required 'data' list")

    items: list[dict[str, Any]] = []
    parser_warnings: list[str] = []
    skipped = 0
    for entry in raw_items:
        if not isinstance(entry, Mapping):
            skipped += 1
            continue
        row, row_warnings = parse_product_row(entry)
        items.append(row)
        parser_warnings.extend(row_warnings)

    if skipped:
        parser_warnings.append(f"malformed_rows: skipped {skipped} non-object item(s) in data[]")

    if raw_items and not items:
        raise ValueError("every entry in search data[] was a non-object")
    if items and all(not (item["product_id"] or item["title"] or item["price_rub"]) for item in items):
        raise ValueError("search data[] items carry no product_id, title, or price")

    total_available = R.coerce_int(payload.get("recordsFiltered"))
    if total_available is None:
        total_available = R.coerce_int(payload.get("recordsTotal"))
    if total_available is not None and total_available < 0:
        total_available = None

    return {
        "items": items,
        "total_available": total_available,
        "inaccurate": bool(payload.get("inaccurate")),
        "search_step": R.coerce_int(payload.get("searchStep")),
        "parser_warnings": parser_warnings,
    }


def _extract_specs(raw: Mapping[str, Any]) -> list[dict[str, str]]:
    """Extract normalized grouped specifications from ``characteristics`` or ``short_characteristics``."""
    specs: list[dict[str, str]] = []
    groups = raw.get("characteristics")
    if isinstance(groups, list):
        for group in groups:
            if not isinstance(group, Mapping):
                continue
            group_title = _clean_text_field(group.get("title"))
            rows = group.get("data")
            if not isinstance(rows, list):
                continue
            for entry in rows:
                if len(specs) >= _MAX_SPECS:
                    return specs
                if not isinstance(entry, Mapping):
                    continue
                label = _clean_text_field(entry.get("name"))
                val = _clean_text_field(entry.get("value"))
                postfix = clean_markup(entry.get("postfix"))
                if postfix and val and not val.endswith(postfix):
                    val = f"{val} {postfix}".strip()
                if label and val:
                    specs.append({"group": group_title, "label": label, "value": val})
    if specs:
        return specs

    short = raw.get("short_characteristics")
    if isinstance(short, list):
        for entry in short:
            if len(specs) >= _MAX_SPECS:
                break
            if not isinstance(entry, Mapping):
                continue
            label = _clean_text_field(entry.get("name"))
            val = _clean_text_field(entry.get("value"))
            postfix = clean_markup(entry.get("postfix"))
            if postfix and val and not val.endswith(postfix):
                val = f"{val} {postfix}".strip()
            if label and val:
                specs.append({"group": "", "label": label, "value": val})
    return specs


def _extract_category_path(raw: Mapping[str, Any]) -> list[str]:
    cats = raw.get("category_array")
    if not isinstance(cats, list):
        return []
    out: list[str] = []
    for node in cats:
        if isinstance(node, Mapping):
            title = _clean_text_field(node.get("title"))
            if title:
                out.append(title)
    return out


def _extract_badges(raw: Mapping[str, Any]) -> list[str]:
    badges = raw.get("badges")
    if not isinstance(badges, list):
        return []
    out: list[str] = []
    for badge in badges:
        if len(out) >= _MAX_BADGES:
            break
        if isinstance(badge, Mapping):
            if badge.get("hide") == 1:
                continue
            text = _clean_text_field(badge.get("text")) or _clean_text_field(badge.get("title"))
            if text and text not in out:
                out.append(text)
    return out


def _extract_description(raw: Mapping[str, Any]) -> str:
    rich = raw.get("rich_content")
    if not isinstance(rich, Mapping):
        return ""
    text = clean_markup(rich.get("content"))
    if len(text) > _MAX_DESCRIPTION_CHARS:
        return text[: _MAX_DESCRIPTION_CHARS - 3].rstrip() + "..."
    return text


def _extract_alternative_mpns(raw: Mapping[str, Any]) -> list[str]:
    alt = raw.get("alternative_pn")
    if not isinstance(alt, list):
        return []
    out: list[str] = []
    for item in alt:
        text = _clean_text_field(item)
        if text and text not in out:
            out.append(text)
    return out


# START_CONTRACT: parse_card_payload
# PURPOSE: Parse GET /api/site/goods/<id> JSON (HTTP 200 or 410) and verify requested product identity.
# INPUTS: Decoded JSON object, HTTP status code, and validated numeric requested_id.
# OUTPUTS: Dict with status ('ok' or 'not_found'), normalized card fields, and parser_warnings.
# SIDE_EFFECTS: Raises ValueError on missing required fields or product_id mismatch.
# END_CONTRACT: parse_card_payload
def parse_card_payload(payload: Any, *, http_status: int, requested_id: str) -> dict[str, Any]:
    """Parse ``GET /api/site/goods/<id>`` JSON response (supporting HTTP 200 and 410)."""
    if not isinstance(payload, Mapping):
        raise ValueError(f"card payload must be a JSON object, got {type(payload).__name__}")

    raw_id = R.coerce_int(payload.get("id"))
    raw_title = _clean_text_field(payload.get("full_title")) or _clean_text_field(payload.get("title"))
    if raw_id is None and not raw_title:
        if http_status in (404, 410):
            msg = _clean_text_field(payload.get("message")) or "product not found"
            return {"status": "not_found", "message": msg}
        raise ValueError("card payload is missing both id and title")

    row, price_warnings = parse_product_row(payload)
    if not row["product_id"]:
        raise ValueError("card payload carries no valid numeric product id")
    if row["product_id"] != requested_id:
        raise ValueError(f"card id mismatch: requested {requested_id}, got {row['product_id']}")
    if not row["title"]:
        raise ValueError(f"card payload for id={requested_id} carries no product title")

    if http_status == 410 and row["in_stock"] is None:
        # HTTP 410 without explicit show_flag still marks an archived/unavailable item.
        row["in_stock"] = False
        row["price_rub"] = None
        row["old_price_rub"] = None
        row["discount_percent"] = None

    row.update(
        {
            "status": "ok",
            "alternative_mpns": _extract_alternative_mpns(payload),
            "category_path": _extract_category_path(payload),
            "description": _extract_description(payload),
            "specs": _extract_specs(payload),
            "badges": _extract_badges(payload),
            "parser_warnings": price_warnings,
        }
    )
    return row


def looks_like_challenge(body: str) -> bool:
    """True when a non-JSON response looks like an anti-bot or WAF challenge wall."""
    if not isinstance(body, str) or not body.strip():
        return False
    lower = body[:16_000].lower()
    return any(marker in lower for marker in _CHALLENGE_MARKERS)


# END_BLOCK_PAYLOAD_PARSERS
