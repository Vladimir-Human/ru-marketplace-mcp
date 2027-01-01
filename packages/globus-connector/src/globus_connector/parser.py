"""Pure Globus hypermarket SSR payload parsers and input validators.

Every function here is pure: no network, no asyncio, no FastMCP, no disk I/O.
Globus serves Next.js SSR pages carrying dehydrated React Query state inside
``<script id="__NEXT_DATA__">``.

Grocery data-truth invariants enforced here:
  - Regular everyday ``price_rub`` NEVER mixes «Мой Глобус» loyalty-card prices
    (``price_representation.comments`` containing «без карты» or «по карте»
    badges — where upstream puts the card price in ``price``/``main_value`` and
    the everyday price in ``cost``/``additional_value``) or bulk-tier prices
    («от N шт» in ``promotions`` type 10 / badge ``display_text``).
  - Missing, zero, negative, boolean or non-finite prices always become ``None``
    (never ``0``).
  - Weighted deli items priced per ``100 г`` (e.g. sliced cheese) keep
    ``price_unit="100 г"`` and ``package_type="weight"`` alongside normalized
    per-kg ``unit_price_rub = round(price_rub * 10, 2)``, never masquerading as
    a whole package or 1 kg price.
"""
# START_MODULE_CONTRACT
# PURPOSE: Parse Globus Next.js __NEXT_DATA__ search/card HTML payloads and validate inputs/redirects purely offline.
# SCOPE: Host-checked ID/URL validation, redirect path guard, kopeck pricing separation, weight/volume/unit normalization.
# DEPENDS: mcp_core.kit, mcp_core.resilience; globus_connector.models_output; stdlib collections.abc,dataclasses,json,math,re,typing,urllib.parse.
# LINKS: M-GLOBUS-PARSER; M-GLOBUS; M-KIT; M-RESILIENCE; R-GLOBUS-CONNECTOR.prices; R-NO-FABRICATION; R-COMPARE-CONDITIONAL-PRICE; R-NAV-HOSTS.invariant.
# KEYWORDS: Мой Глобус, по карте, от N шт, competing tiers.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# compact_product_id: Strip leading zeros from Globus IDs (e.g. 000000000000713696_ST -> 713696_ST).
# parse_product_input: Validate bare Globus product id or host-checked www.globus.ru/products/<slug> URL.
# validate_redirect_path: Strictly validate a /products/<slug> redirect target before following a bare-ID 308 hop.
# extract_next_data: Linearly extract and JSON-decode <script id="__NEXT_DATA__"> from SSR HTML.
# extract_pricing: Check each badge against the main amount before separating card, bulk and ordinary sale prices.
# extract_pack_size: Parse piece pack weight_g or volume_ml from structured attributes or size labels.
# compute_unit_price: Derive normalized per-1-kg or per-1-L everyday unit_price_rub strictly from price_rub.
# parse_search_html: Parse www.globus.ru/search SSR HTML into typed items, pagination, store context and warnings.
# parse_card_html: Parse www.globus.ru/products/<slug> SSR HTML into a typed GlobusCardResponse and warnings.
# END_MODULE_MAP

from __future__ import annotations

import json
import math
import re
import urllib.parse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from mcp_core import resilience as R
from mcp_core.kit import page_link, url_on_hosts

from globus_connector.models_output import (
    GlobusCardResponse,
    GlobusNutritionOut,
    GlobusSearchItemOut,
    GlobusSpecOut,
)

SITE_BASE = "https://www.globus.ru"
DEFAULT_ALLOWED_HOSTS: tuple[str, ...] = ("www.globus.ru", "globus.ru", "online.globus.ru")
IMAGE_HOSTS: tuple[str, ...] = ("image.globus.ru", "digitalone.globus.ru", "www.globus.ru", "globus.ru")

SORT_OPTIONS: dict[str, str] = {
    "default": "default",
    "relevance": "default",
    "popularity": "default",
    "price_asc": "price_asc",
    "price-asc": "price_asc",
    "price_desc": "price_desc",
    "price-desc": "price_desc",
}

_BARE_ID_RE = re.compile(r"^0*([1-9]\d{0,11}_(?:ST|KG))$", re.IGNORECASE)
_PRODUCT_PATH_RE = re.compile(r"^/products/([a-z0-9][a-z0-9._-]{0,180})/?$", re.IGNORECASE)
_BULK_QTY_RE = re.compile(r"\bот\s+([2-9]|[1-9][0-9]{1,3})(?:ти|х|x)?\s*шт\b\.?", re.IGNORECASE)
_Scope = Literal["card", "quantity", "card_and_quantity", "unknown"]
_PACK_SIZE_RE = re.compile(r"(?<![\d.,])(\d{1,5}(?:[.,]\d{1,3})?)\s*(мл|л|гр|г|кг)(?![а-яёa-z0-9])", re.IGNORECASE)
_EAN_RE = re.compile(r"^\d{8,14}$")
_NEXT_DATA_MARKER = '<script id="__NEXT_DATA__"'


@dataclass(frozen=True, slots=True)
class ParsedPricing:
    price_rub: float | None
    card_price_rub: float | None
    wholesale_price_rub: float | None
    wholesale_min_qty: int | None
    old_price_rub: float | None
    discount_percent: int | None
    promotion_scope: _Scope | None = None


# START_BLOCK_INPUT_VALIDATION
def compact_product_id(raw: Any) -> str | None:
    """Normalize a Globus product id by stripping leading zeros and uppercasing suffix."""
    text = R.flatten_text(raw)
    if not text:
        return None
    match = _BARE_ID_RE.fullmatch(text.strip())
    return match.group(1).upper() if match else None


def _strict_host_and_port(parts: urllib.parse.SplitResult) -> bool:
    """Require no userinfo, no leading/trailing dot on host, and only standard HTTP/HTTPS ports."""
    if parts.username is not None or parts.password is not None:
        return False
    if parts.netloc.endswith(":"):
        return False
    host = parts.hostname or ""
    if not host or host.startswith(".") or host.endswith(".") or ".." in host:
        return False
    try:
        port = parts.port
    except ValueError:
        return False
    if parts.scheme == "https":
        return port in (None, 443)
    if parts.scheme == "http":
        return port in (None, 80)
    return False


def parse_product_input(
    raw: str,
    *,
    allowed_hosts: tuple[str, ...] = DEFAULT_ALLOWED_HOSTS,
) -> tuple[str, str] | None:
    """Validate a bare Globus product id or a host-checked ``/products/<slug>`` URL.

    Returns ``("id", "<digits>_ST|KG")``, ``("path", "/products/<slug>")``, or
    ``None`` when the input is malformed, off-host, or points outside ``/products/``.
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or any(ord(ch) < 32 or ch == "\\" for ch in text):
        return None
    if ".." in text or "%2e" in text.lower():
        return None
    compact = compact_product_id(text)
    if compact is not None:
        return ("id", compact)
    if not url_on_hosts(text, allowed_hosts, allow_schemeless=True):
        return None
    try:
        parts = urllib.parse.urlsplit(text)
        if not parts.scheme and "//" not in text:
            parts = urllib.parse.urlsplit("https://" + text)
    except ValueError:
        return None
    if not _strict_host_and_port(parts):
        return None
    match = _PRODUCT_PATH_RE.fullmatch(parts.path)
    if not match:
        return None
    slug = match.group(1)
    if slug in {".", ".."} or ".." in slug:
        return None
    return ("path", f"/products/{slug}")


def validate_redirect_path(
    location: str,
    *,
    expected_id: str | None = None,
    allowed_hosts: tuple[str, ...] = DEFAULT_ALLOWED_HOSTS,
) -> str | None:
    """Validate a 308 canonical product redirect location without leaving allowed hosts."""
    if not isinstance(location, str):
        return None
    text = location.strip()
    if not text or any(ord(ch) < 32 or ch == "\\" for ch in text):
        return None
    if ".." in text or "%2e" in text.lower():
        return None
    if text.startswith("/") and not text.startswith("//"):
        path = urllib.parse.urlsplit(text).path
    elif text.startswith("https://") and url_on_hosts(text, allowed_hosts):
        try:
            parts = urllib.parse.urlsplit(text)
        except ValueError:
            return None
        if not _strict_host_and_port(parts):
            return None
        path = parts.path
    else:
        return None
    match = _PRODUCT_PATH_RE.fullmatch(path)
    if not match:
        return None
    slug = match.group(1)
    if slug in {".", ".."} or ".." in slug:
        return None
    if expected_id:
        slug_u = slug.upper()
        exp_u = expected_id.upper()
        if slug_u != exp_u and not slug_u.endswith(f"-{exp_u}"):
            return None
    return f"/products/{slug}"


# END_BLOCK_INPUT_VALIDATION


# START_BLOCK_NEXT_DATA_EXTRACTION
def extract_next_data(html: str) -> dict[str, Any]:
    """Extract and decode the ``<script id="__NEXT_DATA__">`` JSON object in linear time."""
    if not isinstance(html, str) or not html:
        raise ValueError("Globus SSR response body is empty")
    start_tag = html.find(_NEXT_DATA_MARKER)
    if start_tag < 0:
        raise ValueError("Globus SSR page is missing <script id='__NEXT_DATA__'>")
    json_start = html.find(">", start_tag)
    if json_start < 0:
        raise ValueError("Globus __NEXT_DATA__ script tag is unclosed")
    json_end = html.find("</script>", json_start + 1)
    if json_end < 0:
        raise ValueError("Globus __NEXT_DATA__ closing </script> tag is missing")
    raw_json = html[json_start + 1 : json_end].strip()
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Globus __NEXT_DATA__ is invalid JSON ({exc.msg})") from exc
    if not isinstance(parsed, dict):
        raise ValueError("Globus __NEXT_DATA__ root is not a JSON object")
    return parsed


def _dehydrated_queries(next_data: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    props = next_data.get("props")
    page_props = props.get("pageProps") if isinstance(props, Mapping) else None
    dehydrated = page_props.get("dehydratedState") if isinstance(page_props, Mapping) else None
    queries = dehydrated.get("queries") if isinstance(dehydrated, Mapping) else None
    if not isinstance(queries, list):
        raise ValueError("Globus __NEXT_DATA__ is missing props.pageProps.dehydratedState.queries")
    return [q for q in queries if isinstance(q, Mapping)]


def _extract_store_id(queries: Sequence[Mapping[str, Any]]) -> int | None:
    for q in queries:
        if q.get("queryKey") != "context":
            continue
        state = q.get("state")
        outer = state.get("data") if isinstance(state, Mapping) else None
        inner = outer.get("data") if isinstance(outer, Mapping) else None
        ctx = inner.get("context") if isinstance(inner, Mapping) else None
        if isinstance(ctx, Mapping):
            sid = R.coerce_int(ctx.get("store_id"))
            if sid is not None and sid > 0:
                return sid
    return None


# END_BLOCK_NEXT_DATA_EXTRACTION


# START_BLOCK_PRICING_AND_UNITS
def _kopecks_to_rub(raw: Any) -> float | None:
    """Convert positive integer/numeric kopecks to RUB (float), returning None on 0/negative/bool/invalid."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        try:
            val = float(raw)
        except OverflowError:
            return None
        if not math.isfinite(val) or val <= 0:
            return None
        return R.coerce_price(round(val / 100.0, 2))
    return None


def _coerce_positive_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        try:
            val = float(raw)
        except OverflowError:
            return None
        return val if math.isfinite(val) and val > 0 else None
    if isinstance(raw, str):
        s = raw.strip().replace(",", ".")
        try:
            val = float(s)
        except (ValueError, OverflowError):
            return None
        return val if math.isfinite(val) and val > 0 else None
    return None


def _coerce_nonneg_float(raw: Any) -> float | None:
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
        except (ValueError, OverflowError):
            return None
        return val if math.isfinite(val) and val >= 0 else None
    return None


def _condition_text(value: Any) -> str:
    return " ".join((R.flatten_text(value) or "").casefold().split())


def _is_card_promo(raw: Mapping[str, Any], pr: Mapping[str, Any]) -> bool:
    comments = pr.get("comments")
    if isinstance(comments, list):
        for entry in comments:
            text = _condition_text(entry)
            if "без карты" in text or "по карте" in text:
                return True
    promotions = raw.get("promotions")
    if isinstance(promotions, list):
        for promo in promotions:
            if not isinstance(promo, Mapping):
                continue
            ptype = promo.get("type")
            if not isinstance(ptype, bool) and ptype == 1:
                return True
    visuals = raw.get("visual_objects")
    if isinstance(visuals, list):
        for vo in visuals:
            if isinstance(vo, Mapping) and vo.get("external_id") == "loyalty_card_discount":
                return True
    return False


def _badge_terms(
    raw: Mapping[str, Any],
    main_rub: float | None,
) -> tuple[bool, float | None, int | None, _Scope | None]:
    """Determine main-price loyalty and the displayed bulk tier independently."""
    badges = raw.get("badges")
    if not isinstance(badges, list):
        return False, None, None, None
    main_requires_card = False
    tier: tuple[float, int, _Scope] | None = None
    ambiguous = False
    for badge in badges:
        if not isinstance(badge, Mapping):
            continue
        add_text = _condition_text(badge.get("additional_text"))
        qty_match = _BULK_QTY_RE.search(add_text)
        bulk_price = R.coerce_price(badge.get("display_text")) if qty_match else None
        # A lower tier only exempts its own badge, never a sibling mentioning the main price.
        if "по карте" in add_text and (bulk_price is None or main_rub is None or bulk_price >= main_rub):
            main_requires_card = True
        if not qty_match:
            if "по карте" in add_text and add_text != "по карте":
                ambiguous = True
            continue
        prefix, suffix = add_text[: qty_match.start()].strip(), add_text[qty_match.end() :].strip()
        scope: _Scope = "quantity"
        if (prefix, suffix) in (("по карте", ""), ("", "по карте")):
            scope = "card_and_quantity"
        elif prefix or suffix:
            ambiguous = True
        min_qty = R.coerce_int(qty_match.group(1))
        if bulk_price is None or min_qty is None or min_qty < 2:
            ambiguous = True
            continue
        candidate = (bulk_price, min_qty, scope)
        if tier is None or tier == candidate:
            tier = candidate
        else:
            ambiguous = True
            # Keep the distinct lower tier rather than duplicate the main card amount in both slots.
            if tier[2] == "card_and_quantity" and tier[0] == main_rub and bulk_price < tier[0]:
                tier = candidate
    if tier is None:
        return main_requires_card, None, None, "unknown" if ambiguous else None
    return main_requires_card, tier[0], tier[1], "unknown" if ambiguous else tier[2]


# START_CONTRACT: extract_pricing
# PURPOSE: Keep conditional prices out of everyday price_rub regardless of badge order.
# INPUTS: Raw Globus product mapping containing price, cost, price_representation, badges and promotions.
# OUTPUTS: Tuple of (ParsedPricing, list of diagnostic warning strings).
# SIDE_EFFECTS: None (pure function).
# END_CONTRACT: extract_pricing
def extract_pricing(raw: Mapping[str, Any]) -> tuple[ParsedPricing, list[str]]:
    """Resolve regular, loyalty-card, bulk-tier and old prices without mixing conditional tiers."""
    warnings: list[str] = []
    raw_pr = raw.get("price_representation")
    pr: Mapping[str, Any] = raw_pr if isinstance(raw_pr, Mapping) else {}
    pid = compact_product_id(raw.get("id")) or R.flatten_text(raw.get("id")) or "?"

    raw_main = raw.get("price") if pr.get("main_value") is None else pr["main_value"]
    raw_add = raw.get("cost") if pr.get("additional_value") is None else pr["additional_value"]
    main_rub = _kopecks_to_rub(raw_main)
    add_rub = _kopecks_to_rub(raw_add)

    card_badge, wholesale_price, wholesale_min_qty, scope = _badge_terms(raw, main_rub)
    card_promo = card_badge or _is_card_promo(raw, pr)
    if card_promo:
        if scope is None:
            scope = "card"
        elif scope != "card_and_quantity" or main_rub != wholesale_price:
            scope = "unknown"  # Ambiguous links between badges cannot prove independent rates.
    comments = pr.get("comments")
    if (
        scope
        and isinstance(comments, list)
        and any(_condition_text(c) not in ("", "без карты", "по карте") for c in comments)
    ):
        scope = "unknown"  # An extra restriction cannot be separated from this quote.

    price_rub: float | None
    card_price_rub: float | None = None
    old_price_rub: float | None = None
    discount_percent: int | None = None

    if card_promo:
        card_price_rub = main_rub
        price_rub = add_rub
        if price_rub is None and card_price_rub is not None:
            warnings.append(f"card_only_price: {pid} quotes only a 'Мой Глобус' card price with no everyday price")
        elif price_rub is not None and card_price_rub is not None and card_price_rub >= price_rub:
            warnings.append(f"card_price_conflict: {pid} card_price={card_price_rub} >= price={price_rub}")
            card_price_rub = None
    else:
        price_rub = main_rub
        if add_rub is not None and price_rub is not None:
            if add_rub > price_rub:
                old_price_rub = add_rub
                promotions = raw.get("promotions")
                if isinstance(promotions, list):
                    for promo in promotions:
                        if not isinstance(promo, Mapping):
                            continue
                        ptype = promo.get("type")
                        if not isinstance(ptype, bool) and ptype in (1, 10):
                            continue
                        pct = R.coerce_int(promo.get("discount_percent"))
                        if pct is not None and 1 <= pct <= 99:
                            discount_percent = pct
                            break
            else:
                warnings.append(f"discount_conflict: {pid} old_price={add_rub} <= price={price_rub}")

    if wholesale_price is not None and price_rub is not None and wholesale_price >= price_rub:
        warnings.append(f"wholesale_price_conflict: {pid} wholesale={wholesale_price} >= price={price_rub}")
        wholesale_price, wholesale_min_qty = None, None

    return (
        ParsedPricing(
            price_rub=price_rub,
            card_price_rub=card_price_rub,
            wholesale_price_rub=wholesale_price,
            wholesale_min_qty=wholesale_min_qty,
            promotion_scope=scope,
            old_price_rub=old_price_rub,
            discount_percent=discount_percent,
        ),
        warnings,
    )


def _normalize_package_type(raw: Any) -> Literal["piece", "weight"] | None:
    text = (R.flatten_text(raw) or "").strip().lower()
    if text == "piece":
        return "piece"
    if text == "weight":
        return "weight"
    return None


def _normalize_price_unit(raw: Mapping[str, Any], package_type: Literal["piece", "weight"] | None) -> str | None:
    unit = " ".join((R.flatten_text(raw.get("unit_price_text")) or "").split())
    if unit and unit != "1":
        return unit
    if package_type == "piece":
        return "1 шт"
    basket = " ".join((R.flatten_text(raw.get("unit_basket_text")) or "").split())
    if basket:
        return f"1 {basket}"
    return None


def _normalize_order_unit(raw: Mapping[str, Any], package_type: Literal["piece", "weight"] | None) -> str | None:
    basket = " ".join((R.flatten_text(raw.get("unit_basket_text")) or "").split())
    if basket:
        return basket
    if package_type == "piece":
        return "шт"
    return None


def extract_pack_size(
    text: str | None,
    *,
    package_type: Literal["piece", "weight"] | None,
    attributes: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[int | None, int | None]:
    """Return ``(weight_g, volume_ml)`` for piece goods; weighted items always return ``(None, None)``."""
    if package_type == "weight":
        return None, None
    weight_g: int | None = None
    volume_ml: int | None = None
    if attributes:
        for attr in attributes:
            if not isinstance(attr, Mapping):
                continue
            aid = (R.flatten_text(attr.get("id")) or "").lower()
            vals = attr.get("value")
            first_val = R.flatten_text(vals[0]) if isinstance(vals, list) and vals else R.flatten_text(vals)
            num = _coerce_positive_float(first_val)
            if num is None:
                continue
            if aid == "atr_ru_volume_litr" and num <= 100.0:
                volume_ml = round(num * 1000.0)
            elif aid in {"atr_ru_weight_kg", "atr_ru_net_weight_kg"} and num <= 100.0:
                weight_g = round(num * 1000.0)
            elif aid in {"atr_ru_weight_g", "atr_ru_net_weight_g"} and num <= 100_000.0:
                weight_g = round(num)
    if weight_g is not None or volume_ml is not None:
        return weight_g, volume_ml
    if not text:
        return None, None
    match = _PACK_SIZE_RE.search(text)
    if not match:
        return None, None
    num = _coerce_positive_float(match.group(1))
    if num is None:
        return None, None
    unit = match.group(2).lower()
    if unit == "мл" and num <= 100_000.0:
        return None, round(num)
    if unit == "л" and num <= 100.0:
        return None, round(num * 1000.0)
    if unit in {"г", "гр"} and num <= 100_000.0:
        return round(num), None
    if unit == "кг" and num <= 100.0:
        return round(num * 1000.0), None
    return None, None


def compute_unit_price(
    price_rub: float | None,
    *,
    package_type: Literal["piece", "weight"] | None,
    price_unit: str | None,
    weight_g: int | None,
    volume_ml: int | None,
) -> tuple[float | None, Literal["кг", "л"] | None]:
    """Compute normalized per-1-kg or per-1-L price strictly from everyday ``price_rub``."""
    if price_rub is None or price_rub <= 0:
        return None, None
    norm_unit = " ".join((price_unit or "").lower().split())
    if norm_unit == "100 г":
        return round(price_rub * 10.0, 2), "кг"
    if norm_unit == "1 кг":
        return round(price_rub, 2), "кг"
    if package_type == "piece":
        if volume_ml is not None and volume_ml > 0:
            return round(price_rub / (volume_ml / 1000.0), 2), "л"
        if weight_g is not None and weight_g > 0:
            return round(price_rub / (weight_g / 1000.0), 2), "кг"
    return None, None


def _parse_in_stock(raw: Mapping[str, Any]) -> tuple[bool | None, float | None]:
    active = raw.get("active")
    stock_max = _coerce_nonneg_float(raw.get("quantity_max"))
    if isinstance(active, bool):
        if not active:
            return False, stock_max
        if stock_max is not None and stock_max <= 0:
            return False, stock_max
        return True, stock_max
    return None, stock_max


def _parse_ean(raw: Any) -> str | None:
    text = (R.flatten_text(raw) or "").strip()
    return text if _EAN_RE.fullmatch(text) else None


def _image_url_or_none(raw: Any) -> str | None:
    text = R.flatten_text(raw)
    if not text:
        return None
    return text if text.startswith("https://") and url_on_hosts(text, IMAGE_HOSTS) else None


def _canonical_product_url(raw_url: Any, allowed_hosts: tuple[str, ...] = DEFAULT_ALLOWED_HOSTS) -> str | None:
    link = page_link(raw_url, SITE_BASE, allowed_hosts)
    if not link:
        return None
    return link.rstrip("/")


# END_BLOCK_PRICING_AND_UNITS


# START_BLOCK_SEARCH_AND_CARD_PARSERS
def _compose_search_title(raw: Mapping[str, Any]) -> str | None:
    opt = R.flatten_text(raw.get("name_optional")) or ""
    req = R.flatten_text(raw.get("name_required")) or ""
    combined = f"{opt} {req}".strip()
    if combined:
        return combined
    return R.flatten_text(raw.get("name"))


def _parse_search_item(raw: Mapping[str, Any]) -> tuple[GlobusSearchItemOut | None, list[str]]:
    pid = compact_product_id(raw.get("id"))
    if pid is None:
        return None, ["search_item_skipped: missing valid Globus product id"]
    title = _compose_search_title(raw)
    in_stock, stock_max = _parse_in_stock(raw)
    package_type = _normalize_package_type(raw.get("package_type"))
    price_unit = _normalize_price_unit(raw, package_type)
    order_unit = _normalize_order_unit(raw, package_type)
    size_source = R.flatten_text(raw.get("name_required")) or R.flatten_text(raw.get("weight_text")) or title
    weight_g, volume_ml = extract_pack_size(size_source, package_type=package_type)

    if in_stock is False:
        pricing = ParsedPricing(None, None, None, None, None, None)
        warnings: list[str] = []
        unit_price_rub: float | None = None
        unit_price_unit: Literal["кг", "л"] | None = None
    else:
        pricing, warnings = extract_pricing(raw)
        unit_price_rub, unit_price_unit = compute_unit_price(
            pricing.price_rub,
            package_type=package_type,
            price_unit=price_unit,
            weight_g=weight_g,
            volume_ml=volume_ml,
        )
    preview = raw.get("preview_image")
    image_url = _image_url_or_none(preview.get("url")) if isinstance(preview, Mapping) else None

    return (
        GlobusSearchItemOut(
            product_id=pid,
            title=title,
            ean=_parse_ean(raw.get("ean")),
            price_rub=pricing.price_rub,
            card_price_rub=pricing.card_price_rub,
            wholesale_price_rub=pricing.wholesale_price_rub,
            wholesale_min_qty=pricing.wholesale_min_qty,
            promotion_scope=pricing.promotion_scope,
            old_price_rub=pricing.old_price_rub,
            discount_percent=pricing.discount_percent,
            package_type=package_type,
            price_unit=price_unit,
            price_per=R.flatten_text(raw.get("price_per")),
            weight_g=weight_g,
            volume_ml=volume_ml,
            unit_price_rub=unit_price_rub,
            unit_price_unit=unit_price_unit,
            min_order_qty=_coerce_positive_float(raw.get("basket_min_volume")),
            order_unit=order_unit,
            in_stock=in_stock,
            stock_max=stock_max,
            url=_canonical_product_url(raw.get("url")),
            image_url=image_url,
        ),
        warnings,
    )


def parse_search_html(
    html: str,
) -> tuple[list[GlobusSearchItemOut], int | None, int | None, int | None, list[str]]:
    """Parse ``www.globus.ru/search`` SSR HTML into ``(items, total, total_pages, store_id, warnings)``."""
    next_data = extract_next_data(html)
    queries = _dehydrated_queries(next_data)
    store_id = _extract_store_id(queries)

    search_query: Mapping[str, Any] | None = None
    for q in queries:
        qk = q.get("queryKey")
        if isinstance(qk, list) and qk and qk[0] == "catalog-search-result":
            search_query = q
            break
    if search_query is None:
        raise ValueError("Globus search SSR state is missing the 'catalog-search-result' query")

    state = search_query.get("state")
    data = state.get("data") if isinstance(state, Mapping) else None
    pages = data.get("pages") if isinstance(data, Mapping) else None
    if not isinstance(pages, list) or not pages or not isinstance(pages[0], Mapping):
        raise ValueError("Globus search query is missing pages[0]")
    page_data = pages[0].get("data")
    products = page_data.get("products") if isinstance(page_data, Mapping) else None
    if not isinstance(products, Mapping):
        raise ValueError("Globus search query is missing products object")
    raw_items = products.get("items")
    if not isinstance(raw_items, list):
        raise ValueError("Globus search query is missing products.items list")

    pagination = products.get("pagination")
    total = R.coerce_int(pagination.get("total")) if isinstance(pagination, Mapping) else None
    total_pages = R.coerce_int(pagination.get("total_page")) if isinstance(pagination, Mapping) else None

    items: list[GlobusSearchItemOut] = []
    warnings: list[str] = []
    seen_ids: set[str] = set()
    for raw in raw_items:
        if not isinstance(raw, Mapping):
            warnings.append("search_item_skipped: non-object entry")
            continue
        item, item_warns = _parse_search_item(raw)
        warnings.extend(item_warns)
        if item is None or item.product_id in seen_ids:
            continue
        seen_ids.add(item.product_id)
        items.append(item)

    return items, total, total_pages, store_id, warnings


def _collect_card_attributes(
    product: Mapping[str, Any],
) -> tuple[list[Mapping[str, Any]], list[GlobusSpecOut], dict[str, str]]:
    raw_attrs: list[Mapping[str, Any]] = []
    specs: list[GlobusSpecOut] = []
    seen_labels: set[str] = set()
    by_id: dict[str, str] = {}

    groups = product.get("attribute_groups")
    if isinstance(groups, list):
        for group in groups:
            if not isinstance(group, Mapping):
                continue
            items = group.get("items")
            if isinstance(items, list):
                raw_attrs.extend(it for it in items if isinstance(it, Mapping))
    shelf = product.get("shelf_life")
    if isinstance(shelf, Mapping) and isinstance(shelf.get("items"), list):
        raw_attrs.extend(it for it in shelf["items"] if isinstance(it, Mapping))

    for attr in raw_attrs:
        label = R.flatten_text(attr.get("name"))
        vals = attr.get("value")
        if isinstance(vals, list):
            parts = [R.flatten_text(v) for v in vals]
            value = ", ".join(p for p in parts if p)
        else:
            value = R.flatten_text(vals) or ""
        if not label or not value:
            continue
        aid = (R.flatten_text(attr.get("id")) or "").lower()
        if aid and aid not in by_id:
            by_id[aid] = value
        if label not in seen_labels and len(specs) < 30:
            seen_labels.add(label)
            specs.append(GlobusSpecOut(label=label, value=value))

    return raw_attrs, specs, by_id


def _parse_nutrition(raw: Any) -> GlobusNutritionOut | None:
    if not isinstance(raw, Mapping):
        return None
    energy = _coerce_nonneg_float(raw.get("energy"))
    protein = _coerce_nonneg_float(raw.get("protein"))
    fat = _coerce_nonneg_float(raw.get("fat"))
    carbs = _coerce_nonneg_float(raw.get("carbohydrate"))
    if all(v is None for v in (energy, protein, fat, carbs)):
        return None
    return GlobusNutritionOut(energy_kcal=energy, protein_g=protein, fat_g=fat, carbohydrate_g=carbs)


def parse_card_html(html: str, *, fallback_url: str | None = None) -> tuple[GlobusCardResponse, list[str]]:
    """Parse ``www.globus.ru/products/<slug>`` SSR HTML into a typed card and validation warnings."""
    next_data = extract_next_data(html)
    queries = _dehydrated_queries(next_data)
    store_id = _extract_store_id(queries)

    detail_query: Mapping[str, Any] | None = None
    for q in queries:
        qk = q.get("queryKey")
        if isinstance(qk, list) and qk and qk[0] == "product-detail":
            detail_query = q
            break
    if detail_query is None:
        raise ValueError("Globus product card SSR state is missing 'product-detail'")

    state = detail_query.get("state")
    outer = state.get("data") if isinstance(state, Mapping) else None
    inner = outer.get("data") if isinstance(outer, Mapping) else None
    product = inner.get("product") if isinstance(inner, Mapping) else None
    if not isinstance(product, Mapping):
        raise ValueError("Globus product card SSR state is missing data.product object")

    pid = compact_product_id(product.get("id"))
    title = R.flatten_text(product.get("name"))
    if pid is None or not title:
        raise ValueError("Globus product card is missing valid product id or title")

    in_stock, stock_max = _parse_in_stock(product)
    package_type = _normalize_package_type(product.get("package_type"))
    price_unit = _normalize_price_unit(product, package_type)
    order_unit = _normalize_order_unit(product, package_type)
    raw_attrs, specs, by_id = _collect_card_attributes(product)
    weight_g, volume_ml = extract_pack_size(
        R.flatten_text(product.get("weight_text")) or title,
        package_type=package_type,
        attributes=raw_attrs,
    )
    if in_stock is False:
        pricing = ParsedPricing(None, None, None, None, None, None)
        warnings: list[str] = ["info:out_of_stock: Globus product is out of stock (prices cleared)"]
        unit_price_rub: float | None = None
        unit_price_unit: Literal["кг", "л"] | None = None
    else:
        pricing, warnings = extract_pricing(product)
        unit_price_rub, unit_price_unit = compute_unit_price(
            pricing.price_rub,
            package_type=package_type,
            price_unit=price_unit,
            weight_g=weight_g,
            volume_ml=volume_ml,
        )
        if pricing.price_rub is None and pricing.card_price_rub is None:
            warnings.append("no_price: Globus product card returned no readable price")

    brand_obj = product.get("brand")
    brand = R.flatten_text(brand_obj.get("name")) if isinstance(brand_obj, Mapping) else R.flatten_text(brand_obj)
    if not brand:
        brand = by_id.get("atr_pt_brand")

    image_url: str | None = None
    gallery = product.get("image_gallery")
    if isinstance(gallery, list) and gallery and isinstance(gallery[0], Mapping):
        image_url = _image_url_or_none(gallery[0].get("src") or gallery[0].get("low_src"))
    if image_url is None:
        images = product.get("images")
        if isinstance(images, list) and images and isinstance(images[0], Mapping):
            image_url = _image_url_or_none(images[0].get("url"))

    resolved_url = _canonical_product_url(product.get("url")) or _canonical_product_url(fallback_url)

    card = GlobusCardResponse(
        status="success",
        product_id=pid,
        store_id=store_id,
        title=title,
        brand=brand,
        ean=_parse_ean(product.get("ean")),
        vendor_code=R.flatten_text(product.get("vendor_code")),
        price_rub=pricing.price_rub,
        card_price_rub=pricing.card_price_rub,
        wholesale_price_rub=pricing.wholesale_price_rub,
        wholesale_min_qty=pricing.wholesale_min_qty,
        promotion_scope=pricing.promotion_scope,
        old_price_rub=pricing.old_price_rub,
        discount_percent=pricing.discount_percent,
        package_type=package_type,
        price_unit=price_unit,
        price_per=R.flatten_text(product.get("price_per")),
        weight_g=weight_g,
        volume_ml=volume_ml,
        unit_price_rub=unit_price_rub,
        unit_price_unit=unit_price_unit,
        min_order_qty=_coerce_positive_float(product.get("basket_min_volume")),
        order_step=_coerce_positive_float(product.get("basket_step")),
        order_unit=order_unit,
        in_stock=in_stock,
        stock_max=stock_max,
        ingredients=by_id.get("atr_ru_ingredients_list"),
        country=by_id.get("atr_pt_country_of_origin"),
        producer=by_id.get("atr_ru_producer"),
        shelf_life=by_id.get("atr_ru_shelf_life_val_uom"),
        storage_temp=by_id.get("atr_ru_shelflife_temperature1_formula"),
        nutrition=_parse_nutrition(product.get("food_energy")),
        specs=specs,
        url=resolved_url,
        image_url=image_url,
    )
    return card, warnings


# END_BLOCK_SEARCH_AND_CARD_PARSERS
