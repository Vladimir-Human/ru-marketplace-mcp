"""Pure parsing, URL/ID validation and price normalization for Gold Apple (goldapple.ru).

Zero network, browser, or filesystem I/O lives in this module. Every function
operates deterministically on decoded JSON structures or raw strings so offline
tests exercise the exact production parser against real live captures.

Key upstream truths verified live 2026-12-04 on goldapple.ru (warm Chrome CDP):
  * Anonymous HTTP to ``/`` receives HTTP 200 (19.6 KB) «Gold Apple — checking device»
    JS interstitial; anonymous HTTP to ``/front/api/*`` and ``/web/api/*`` returns
    HTTP 403 (457 B nginx ``#c8df34`` error HTML).
  * Inside warm Chrome CDP, same-origin GET ``/front/api/search/autocomplete``
    and GET ``/front/api/catalog/product-card/base`` answer HTTP 200 JSON cleanly
    (whereas POST ``/front/api/catalog/search-products`` and POST
    ``/web/api/v3/catalog/redirect`` receive HTTP 403).
  * **Loyalty-card price traps (both endpoints):**
    - On ``search/autocomplete``, when ``hasLoyalty=true``, Gold Apple places the
      conditional loyalty-card price inside BOTH ``price.loyalty`` AND ``price.actual``,
      while everyday price lives in ``price.regular``.
    - On ``product-card/base``, when ``viewOptions.type == "bestLoyalty"``, Gold
      Apple places the everyday price in ``price.regular`` & ``price.actual`` and
      places the LOWER loyalty price in BOTH ``price.loyalty`` AND ``price.old``!
    - On public non-loyalty sales, ``price.discount`` holds the everyday sale
      price and ``price.old`` / ``price.regular`` holds the strikethrough price.
    Our ``resolve_prices()`` handles all shapes uniformly: everyday ``price_rub``
    NEVER takes a conditional loyalty price, ``card_price_rub`` holds ``loyalty``,
    and ``old_price_rub``/``discount_percent`` reflect everyday discounts only.
  * **Zero-query fallback trap:** on unmatched queries, Diginetica autocomplete
    returns ``suggestions=[]``, ``bubbles=[]``, ``popularRequests=[]``,
    ``categories=[]``, and injects 10 unrelated fallback recommendations into
    ``products``. ``is_zero_match_fallback()`` detects this and returns an honest
    empty result with ``info:no_results`` instead of unrelated recommendations.
  * **OOS:** when ``inStock=false``, all prices and discounts are cleared to ``None``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Pure URL/itemId/cityId validation, loyalty-safe price resolution, zero-match fallback filtering and JSON parsing for Gold Apple.
# SCOPE: Pure deterministic parsing only; no asyncio, httpx, FastMCP, Playwright, or filesystem I/O.
# DEPENDS: mcp_core.kit (page_link, url_on_hosts); mcp_core.resilience; models_output; stdlib html, math, re, urllib.parse, collections.abc, typing.
# LINKS: M-GOLDAPPLE; M-GOLDAPPLE-PARSER; M-KIT; M-RESILIENCE; R-GOLDAPPLE-CONNECTOR; R-NO-FABRICATION; R-INPUT-TRUST; R-NAV-HOSTS.invariant; R-OUTPUT-PAGE-URLS.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# extract_item_id: Strictly validate bare positive itemId or PAGE_HOSTS /<id>-<slug> URL with standard ports.
# validate_city_id: Strictly validate public FIAS UUID for cityId query parameter.
# build_search_api_path / build_card_api_path: Build canonical same-origin /front/api GET paths.
# parse_money_object: Convert RUB {currency, amount, denominator} objects to float rubles, refusing non-RUB/<=0/non-finite.
# resolve_prices: Separate everyday price_rub, old_price_rub, conditional card_price_rub and everyday discount_percent; clear on OOS.
# expand_image_url: Expand Gold Apple ${screen}.${format} image URL templates confined to IMAGE_HOSTS.
# is_zero_match_fallback: Detect Diginetica zero-query recommendation fallbacks on unmatched search queries.
# parse_search_payload: Parse /front/api/search/autocomplete envelope into normalized GoldappleSearchItemOut list + suggestions.
# parse_card_payload: Parse /front/api/catalog/product-card/base envelope with strict itemId identity check and variants.
# looks_like_device_check / looks_like_waf_403: Classify Gold Apple device-check and nginx WAF HTML walls.
# END_MODULE_MAP

from __future__ import annotations

import html as html_lib
import math
import re
import urllib.parse
from collections.abc import Mapping
from typing import Any

from mcp_core import resilience as R
from mcp_core.kit import page_link, url_on_hosts

from goldapple_connector.models_output import (
    GoldappleCardResponse,
    GoldappleSearchItemOut,
    GoldappleSpecOut,
    GoldappleVariantOut,
)

# START_BLOCK_CONSTANTS
SITE_BASE = "https://goldapple.ru"
PAGE_HOSTS: tuple[str, ...] = ("goldapple.ru", "www.goldapple.ru")
ALLOWED_HOSTS: tuple[str, ...] = PAGE_HOSTS
IMAGE_HOSTS: tuple[str, ...] = (
    "cdn-01.goldapple.ru",
    "ccdn.goldapple.ru",
    "pcdn.goldapple.ru",
    "goldapple.ru",
    "www.goldapple.ru",
)
DEFAULT_CITY_ID = "0c5b2444-70a0-4932-980c-b4dc0d3f02b5"

# Observed Gold Apple itemIds: 10..11 digits (e.g. 3216800006, 7195500004, 19000470510).
# Accept positive 6..15 digits with no leading zero.
_ITEM_ID_DIGITS = r"[1-9]\d{5,14}"
_BARE_ID_RE = re.compile(rf"^{_ITEM_ID_DIGITS}$")
_SAFE_SLUG = r"(?!\.{1,2}(?:/|$))[A-Za-z0-9._-]+"
_PRODUCT_PATH_RE = re.compile(rf"^/({_ITEM_ID_DIGITS})(?:-{_SAFE_SLUG})?/?$", re.I)
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_TOKEN_RE = re.compile(r"[0-9A-Za-zА-Яа-яЁё]+")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_MAX_DESCRIPTION_CHARS = 2_000
_MAX_SPECS = 60
_MAX_VARIANTS = 50
# END_BLOCK_CONSTANTS


# START_BLOCK_HOSTS_AND_IDS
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
    """Validate URL strictly on ``hosts`` with standard ports and no userinfo/control/trailing-dot traps."""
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
    raw_host = parts.netloc.split(":", 1)[0].lower()
    if not raw_host or raw_host.startswith(".") or raw_host.endswith(".") or ".." in raw_host:
        return None
    if raw_host not in {h.lower() for h in hosts}:
        return None
    if not url_on_hosts(candidate, hosts):
        return None
    return parts


# START_CONTRACT: extract_item_id
# PURPOSE: Extract a validated positive numeric Gold Apple itemId from a bare SKU or PAGE_HOSTS URL.
# INPUTS: Caller-supplied raw string (bare digits or goldapple.ru/<itemId>-<slug> URL/path).
# OUTPUTS: Validated positive 6..15-digit itemId string, or None on malformed/off-host/port/traversal input.
# SIDE_EFFECTS: None.
# END_CONTRACT: extract_item_id
def extract_item_id(raw: str) -> str | None:
    """Validate bare numeric Gold Apple itemId or host/port-checked goldapple.ru product URL."""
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


def validate_city_id(raw: str | None) -> str:
    """Validate a public FIAS city UUID or fall back to Moscow default."""
    if isinstance(raw, str) and _UUID_RE.fullmatch(raw.strip()):
        return raw.strip().lower()
    return DEFAULT_CITY_ID


def build_search_api_path(query: str, *, city_id: str) -> str:
    """Build same-origin GET path for Gold Apple search autocomplete JSON."""
    cid = validate_city_id(city_id)
    params = urllib.parse.urlencode({"locale": "ru", "query": query.strip(), "cityId": cid, "regionId": cid})
    return f"/front/api/search/autocomplete?{params}"


def build_card_api_path(item_id: str, *, city_id: str) -> str:
    """Build same-origin GET path for Gold Apple product-card/base JSON."""
    cid = validate_city_id(city_id)
    params = urllib.parse.urlencode({"locale": "ru", "itemId": item_id, "cityId": cid})
    return f"/front/api/catalog/product-card/base?{params}"


def clean_html(value: object) -> str:
    """Strip HTML tags and unescape entities into clean single-spaced plain text."""
    if not isinstance(value, str) or not value.strip():
        return ""
    stripped = _HTML_TAG_RE.sub(" ", value)
    return _WS_RE.sub(" ", html_lib.unescape(stripped)).strip()


def expand_image_url(raw_images: Any) -> str | None:
    """Expand Gold Apple's ``${screen}.${format}`` image URL template strictly within ``IMAGE_HOSTS``."""
    if not isinstance(raw_images, list):
        return None
    for entry in raw_images[:3]:
        if isinstance(entry, str):
            cand = entry.strip()
        elif isinstance(entry, Mapping):
            tmpl = entry.get("url")
            if not isinstance(tmpl, str) or not tmpl.strip():
                continue
            screens = entry.get("screen")
            formats = entry.get("format")
            screen = screens[0] if isinstance(screens, list) and screens and isinstance(screens[0], str) else "fullhd"
            fmt = formats[0] if isinstance(formats, list) and formats and isinstance(formats[0], str) else "webp"
            cand = tmpl.replace("${screen}", screen).replace("${format}", fmt).strip()
        else:
            continue
        if not cand or "\\" in cand or "$" in cand:
            continue
        if cand.startswith("https://") and url_on_hosts(cand, IMAGE_HOSTS):
            return cand
    return None


# END_BLOCK_HOSTS_AND_IDS


# START_BLOCK_PRICES_AND_WALLS
def looks_like_device_check(text: str) -> bool:
    """Detect Gold Apple's JS device-check interstitial HTML."""
    low = (text or "")[:8000].lower()
    return (
        "gold apple — checking device" in low
        or "checking device" in low
        or "/xpvnsulc/" in low
        or "/__qrator/" in low
        or "smartcaptcha" in low
        or "cf-challenge" in low
    )


def looks_like_waf_403(status: int, text: str) -> bool:
    """Detect Gold Apple's nginx/iDWall 403 error HTML (`#c8df34`)."""
    if status == 403:
        return True
    low = (text or "")[:2000].lower()
    return "#c8df34" in low and "an error occurred" in low


def parse_money_object(raw: Any) -> float | None:
    """Convert Gold Apple ``{currency, amount, denominator}`` to positive finite RUB float or None."""
    if not isinstance(raw, Mapping):
        return None
    currency = raw.get("currency")
    if currency is not None and str(currency).strip().upper() != "RUB":
        return None
    amount = raw.get("amount")
    if amount is None or isinstance(amount, bool):
        return None
    try:
        num = float(amount)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(num) or num <= 0:
        return None
    denom_raw = raw.get("denominator", 1)
    if isinstance(denom_raw, bool):
        return None
    try:
        denom = float(denom_raw) if denom_raw is not None else 1.0
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(denom) or denom <= 0:
        return None
    val = round(num / denom, 2)
    return R.coerce_price(val)


# START_CONTRACT: resolve_prices
# PURPOSE: Separate everyday price_rub, strikethrough old_price_rub, conditional card_price_rub and everyday discount_percent.
# INPUTS: Gold Apple price object mapping and in_stock boolean/None.
# OUTPUTS: (price_rub, old_price_rub, card_price_rub, discount_percent); all None when OOS.
# SIDE_EFFECTS: None.
# END_CONTRACT: resolve_prices
def resolve_prices(
    price_obj: Any,
    *,
    in_stock: bool | None,
) -> tuple[float | None, float | None, float | None, int | None]:
    """Resolve Gold Apple prices without ever leaking loyalty-card prices into ``price_rub``."""
    if in_stock is False or not isinstance(price_obj, Mapping):
        return None, None, None, None

    regular = parse_money_object(price_obj.get("regular"))
    discount = parse_money_object(price_obj.get("discount"))
    loyalty = parse_money_object(price_obj.get("loyalty"))
    actual = parse_money_object(price_obj.get("actual"))
    old = parse_money_object(price_obj.get("old"))
    raw_view_opts = price_obj.get("viewOptions")
    view_opts: Mapping[str, Any] = raw_view_opts if isinstance(raw_view_opts, Mapping) else {}
    view_type = str(view_opts.get("type") or "").strip().lower()
    has_loyalty = bool(price_obj.get("hasLoyalty")) or loyalty is not None or view_type == "bestloyalty"

    # Everyday price_rub: public discount wins; under loyalty mode use regular (never loyalty/actual-when-loyalty).
    price_rub: float | None
    if discount is not None:
        price_rub = discount
    elif has_loyalty:
        price_rub = regular
    else:
        price_rub = actual if actual is not None else regular

    # Conditional loyalty-card price strictly separate.
    card_price_rub: float | None = None
    if loyalty is not None and (price_rub is None or loyalty < price_rub):
        card_price_rub = loyalty

    # Everyday strikethrough old price: ignore bestLoyalty's inverted price.old (where old == loyalty < regular).
    old_candidate: float | None = None
    if view_type != "bestloyalty":
        if old is not None and old != loyalty:
            old_candidate = old
        elif discount is not None and regular is not None:
            old_candidate = regular
    old_price_rub = (
        old_candidate if (price_rub is not None and old_candidate is not None and old_candidate > price_rub) else None
    )

    discount_percent: int | None = None
    if price_rub is not None and old_price_rub is not None and old_price_rub > price_rub:
        pct = round((1.0 - price_rub / old_price_rub) * 100)
        if 1 <= pct <= 99:
            discount_percent = pct

    return price_rub, old_price_rub, card_price_rub, discount_percent


def _compose_title(brand: str | None, name: str | None, product_type: str | None) -> str | None:
    parts: list[str] = []
    for part in (brand, name):
        if part and part.lower() not in " ".join(parts).lower():
            parts.append(part)
    head = " ".join(parts).strip()
    if product_type and product_type.lower() not in head.lower():
        return f"{head} — {product_type}" if head else product_type
    return head or None


def _extract_volume_or_shade(attrs: Any) -> str | None:
    if not isinstance(attrs, Mapping):
        return None
    parts: list[str] = []
    colors = attrs.get("colors")
    if isinstance(colors, Mapping):
        color_name = R.flatten_text(colors.get("name"))
        if color_name:
            parts.append(color_name)
    elif isinstance(colors, str) and colors.strip():
        parts.append(colors.strip())
    units = attrs.get("units")
    if isinstance(units, Mapping):
        cur = R.flatten_text(units.get("currentUnitValue"))
        unit_name = R.flatten_text(units.get("name"))
        if cur:
            parts.append(f"{cur} {unit_name}".strip())
    elif isinstance(units, str) and units.strip():
        parts.append(units.strip())
    return ", ".join(parts) or None


def _extract_promo_note(raw_promo: Any) -> str | None:
    if not isinstance(raw_promo, Mapping):
        return None
    code = R.flatten_text(raw_promo.get("displayCode"))
    profit = R.flatten_text(raw_promo.get("profit"))
    if code and profit:
        return f"Промокод {code} ({profit})"
    if code:
        return f"Промокод {code}"
    return None


def _extract_reviews(raw_reviews: Any) -> tuple[float | None, int | None]:
    if not isinstance(raw_reviews, Mapping):
        return None, None
    rating = R.coerce_rating(raw_reviews.get("rating"))
    count = R.coerce_int(raw_reviews.get("reviewsCount"))
    if count is not None and count < 0:
        count = None
    if rating is not None and (rating <= 0.0 or count == 0):
        rating = None
    return rating, count


# END_BLOCK_PRICES_AND_WALLS


# START_BLOCK_SEARCH_AND_CARD_PARSERS
def is_zero_match_fallback(query: str, data: Mapping[str, Any]) -> bool:
    """Detect Diginetica zero-query fallback recommendations on unmatched queries."""
    products = data.get("products")
    if not isinstance(products, list) or not products:
        return False
    for signal_key in ("suggestions", "popularRequests", "bubbles", "categories"):
        val = data.get(signal_key)
        if isinstance(val, list) and len(val) > 0:
            return False

    q_tokens = [tok.casefold() for tok in _TOKEN_RE.findall(query) if len(tok) >= 3]
    if not q_tokens:
        return False
    for prod in products:
        if not isinstance(prod, Mapping):
            continue
        haystack = " ".join(
            str(prod.get(k) or "") for k in ("brand", "name", "productType", "url", "itemId")
        ).casefold()
        if any(tok in haystack for tok in q_tokens):
            return False
    return True


def parse_search_item(raw: Mapping[str, Any]) -> GoldappleSearchItemOut:
    """Normalize one Gold Apple autocomplete product entry."""
    item_id = _safe_id_str(raw.get("itemId"))
    if item_id and not _BARE_ID_RE.fullmatch(item_id):
        item_id = None
    main_var = _safe_id_str(raw.get("mainVariantItemId"))
    brand = R.flatten_text(raw.get("brand")) or None
    name = R.flatten_text(raw.get("name")) or None
    product_type = R.flatten_text(raw.get("productType")) or None
    title = _compose_title(brand, name, product_type)
    in_stock = raw.get("inStock") if isinstance(raw.get("inStock"), bool) else None
    price_obj = raw.get("price")
    price_rub, old_price_rub, card_price_rub, discount_percent = resolve_prices(price_obj, in_stock=in_stock)
    raw_vo = price_obj.get("viewOptions") if isinstance(price_obj, Mapping) else None
    view_opts: Mapping[str, Any] = raw_vo if isinstance(raw_vo, Mapping) else {}
    price_from = view_opts.get("priceFrom") if isinstance(view_opts.get("priceFrom"), bool) else None
    rating, review_count = _extract_reviews(raw.get("reviews"))
    norm_url = page_link(raw.get("url"), SITE_BASE, PAGE_HOSTS) or None

    return GoldappleSearchItemOut(
        item_id=item_id,
        main_variant_item_id=main_var or None,
        brand=brand,
        product_line=name,
        product_type=product_type,
        title=title,
        price_rub=price_rub,
        old_price_rub=old_price_rub,
        card_price_rub=card_price_rub,
        discount_percent=discount_percent,
        price_from=price_from,
        promo_note=_extract_promo_note(raw.get("promocode")),
        volume_or_shade=_extract_volume_or_shade(raw.get("attributes")),
        rating=rating,
        review_count=review_count,
        in_stock=in_stock,
        url=norm_url,
        image_url=expand_image_url(raw.get("imageUrls")),
    )


def parse_search_payload(
    envelope: Mapping[str, Any], *, query: str
) -> tuple[list[GoldappleSearchItemOut], list[str], bool]:
    """Parse ``/front/api/search/autocomplete`` JSON into ``(items, suggestions, zero_match_fallback)``."""
    if not isinstance(envelope, Mapping):
        raise ValueError("goldapple search payload must be a JSON object")
    data = envelope.get("data")
    if not isinstance(data, Mapping):
        raise ValueError("goldapple search payload missing 'data' object")
    raw_products = data.get("products")
    if not isinstance(raw_products, list):
        raise ValueError("goldapple search payload missing 'data.products' list")

    suggestions: list[str] = []
    if isinstance(data.get("suggestions"), list):
        for entry in data["suggestions"][:10]:
            if isinstance(entry, Mapping):
                q_txt = R.flatten_text(entry.get("query"))
                if q_txt and q_txt not in suggestions:
                    suggestions.append(q_txt)

    if is_zero_match_fallback(query, data):
        return [], [], True

    items = [parse_search_item(prod) for prod in raw_products if isinstance(prod, Mapping)]
    return items, suggestions, False


def _format_variant_attr(attrs_value: Any, top_attrs: Any) -> str | None:
    if not isinstance(attrs_value, Mapping):
        return None
    parts: list[str] = []
    color = R.flatten_text(attrs_value.get("colors"))
    if color:
        parts.append(color)
    unit_val = R.flatten_text(attrs_value.get("units"))
    if unit_val:
        unit_label = ""
        if isinstance(top_attrs, Mapping) and isinstance(top_attrs.get("units"), Mapping):
            unit_label = R.flatten_text(top_attrs["units"].get("unit")) or ""
        parts.append(f"{unit_val} {unit_label}".strip())
    return ", ".join(parts) or None


def _parse_description_and_specs(raw_desc_list: Any) -> tuple[str | None, list[GoldappleSpecOut]]:
    if not isinstance(raw_desc_list, list):
        return None, []
    desc_parts: list[str] = []
    specs: list[GoldappleSpecOut] = []
    for block in raw_desc_list:
        if not isinstance(block, Mapping):
            continue
        content = clean_html(block.get("content"))
        if content and len(desc_parts) < 2:
            desc_parts.append(content)
        attrs = block.get("attributes")
        if isinstance(attrs, list):
            for attr in attrs:
                if not isinstance(attr, Mapping) or len(specs) >= _MAX_SPECS:
                    continue
                k = R.flatten_text(attr.get("key"))
                v = R.flatten_text(attr.get("value"))
                if k and v:
                    specs.append(GoldappleSpecOut(label=k, value=v))
    desc = "\n\n".join(desc_parts)[:_MAX_DESCRIPTION_CHARS] if desc_parts else None
    return desc, specs


def _select_card_variant(
    raw_variants: list[Any],
    *,
    requested_id: str,
    top_id: str,
    top_attrs: Any,
) -> tuple[Mapping[str, Any], list[GoldappleVariantOut]]:
    """Scan all variants to verify ``requested_id`` strictly and cap serialized variants to ``_MAX_VARIANTS``."""
    matched_variant: Mapping[str, Any] | None = None
    matched_variant_out: GoldappleVariantOut | None = None
    any_variant_has_id = False
    variants_out: list[GoldappleVariantOut] = []
    for var in raw_variants:
        if not isinstance(var, Mapping):
            continue
        vid = _safe_id_str(var.get("itemId")) or ""
        if not vid:
            continue
        any_variant_has_id = True
        is_match = vid == requested_id
        if not is_match and len(variants_out) >= _MAX_VARIANTS:
            continue
        v_stock = var.get("inStock") if isinstance(var.get("inStock"), bool) else None
        v_price, v_old, v_card, v_disc = resolve_prices(var.get("price"), in_stock=v_stock)
        v_out = GoldappleVariantOut(
            item_id=vid,
            shade_or_volume=_format_variant_attr(var.get("attributesValue"), top_attrs),
            price_rub=v_price,
            old_price_rub=v_old,
            card_price_rub=v_card,
            discount_percent=v_disc,
            in_stock=v_stock,
            url=page_link(var.get("url"), SITE_BASE, PAGE_HOSTS) or None,
        )
        if len(variants_out) < _MAX_VARIANTS:
            variants_out.append(v_out)
        if is_match:
            matched_variant = var
            matched_variant_out = v_out

    if matched_variant_out is not None and not any(v.item_id == requested_id for v in variants_out):
        if len(variants_out) >= _MAX_VARIANTS:
            variants_out[-1] = matched_variant_out
        else:
            variants_out.append(matched_variant_out)

    if any_variant_has_id:
        if matched_variant is None:
            raise ValueError(
                f"card item_id mismatch: requested {requested_id!r} not found in variants (top itemId={top_id!r})"
            )
        return matched_variant, variants_out
    if top_id != requested_id:
        raise ValueError(f"card item_id mismatch: requested {requested_id!r}, got {top_id!r}")
    if not isinstance(raw_variants[0], Mapping):
        raise ValueError("goldapple card variant entry is malformed")
    return raw_variants[0], variants_out


# START_CONTRACT: parse_card_payload
# PURPOSE: Parse Gold Apple /front/api/catalog/product-card/base JSON and strictly verify requested itemId.
# INPUTS: Decoded JSON envelope, requested_id, tier string.
# OUTPUTS: (GoldappleCardResponse, warnings); raises ValueError on structural drift or itemId mismatch.
# SIDE_EFFECTS: None.
# END_CONTRACT: parse_card_payload
def parse_card_payload(
    envelope: Mapping[str, Any],
    *,
    requested_id: str,
    tier: str,
) -> tuple[GoldappleCardResponse, list[str]]:
    """Parse ``/front/api/catalog/product-card/base`` with strict SKU identity verification."""
    if not isinstance(envelope, Mapping):
        raise ValueError("goldapple card payload must be a JSON object")
    data = envelope.get("data")
    if not isinstance(data, Mapping):
        raise ValueError("goldapple card payload missing 'data' object")

    top_id = _safe_id_str(data.get("itemId") if data.get("itemId") is not None else data.get("id")) or ""
    raw_variants = data.get("variants")
    if not isinstance(raw_variants, list) or not raw_variants:
        raise ValueError("goldapple card payload missing non-empty 'data.variants' list")

    top_attrs = data.get("attributes")
    selected_var, variants_out = _select_card_variant(
        raw_variants, requested_id=requested_id, top_id=top_id, top_attrs=top_attrs
    )

    brand = R.flatten_text(data.get("brand")) or None
    name = R.flatten_text(data.get("name")) or None
    product_type = R.flatten_text(data.get("productType")) or None
    title = _compose_title(brand, name, product_type)
    in_stock = selected_var.get("inStock") if isinstance(selected_var.get("inStock"), bool) else None
    price_rub, old_price_rub, card_price_rub, discount_percent = resolve_prices(
        selected_var.get("price"), in_stock=in_stock
    )
    url = page_link(selected_var.get("url"), SITE_BASE, PAGE_HOSTS) or f"{SITE_BASE}/{requested_id}"
    image_url = expand_image_url(selected_var.get("imageUrls"))
    description, specs = _parse_description_and_specs(data.get("productDescription"))

    crumbs: list[str] = []
    if isinstance(data.get("breadcrumbs"), list):
        for bc in data["breadcrumbs"]:
            if isinstance(bc, Mapping):
                txt = R.flatten_text(bc.get("text"))
                if txt and txt.lower() != "главная":
                    crumbs.append(txt)
    category_path = " / ".join(crumbs) if crumbs else None

    main_var = _safe_id_str(data.get("mainVariantItemId"))

    warnings: list[str] = []
    if in_stock is False:
        warnings.append("info:out_of_stock: product is currently out of stock (prices cleared to None)")
    elif price_rub is None:
        if card_price_rub is not None:
            warnings.append(
                "info:loyalty_card_price_only: card quotes only a conditional loyalty-card price; price_rub kept null"
            )
        else:
            warnings.append("no_card_price: card has no readable everyday price — verify manually")

    result = GoldappleCardResponse(
        item_id=requested_id,
        main_variant_item_id=main_var or None,
        brand=brand,
        product_line=name,
        product_type=product_type,
        title=title,
        price_rub=price_rub,
        old_price_rub=old_price_rub,
        card_price_rub=card_price_rub,
        discount_percent=discount_percent,
        volume_or_shade=_format_variant_attr(selected_var.get("attributesValue"), top_attrs),
        in_stock=in_stock,
        is_adult=data.get("isAdult") if isinstance(data.get("isAdult"), bool) else None,
        category_path=category_path,
        description=description,
        specs=specs,
        variants=variants_out,
        url=url,
        image_url=image_url,
        tier_used=tier,
    )
    return result, warnings


# END_BLOCK_SEARCH_AND_CARD_PARSERS
