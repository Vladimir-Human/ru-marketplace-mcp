"""Pure URL/slug validation, initElementData extraction and grocery normalization for Dixy (dixy.ru).

Zero network, browser, cache or filesystem I/O lives in this module.

Live observations captured 2026-12-04 (https://dixy.ru):
  * ``dixy.ru`` sits behind QRATOR (``server: QRATOR``); plain anonymous
    requests to ``/ajax/listing-json.php`` without session/referer return
    ``HTTP 403 Forbidden (Transaction ID: ...)``.
  * Search answers structured JSON at
    ``/ajax/listing-json.php?block=product-list&sid=0&perPage=<N>&page=<P>&searchQuery=<q>&getFullData&gl_filter=&useTracking=true&collect_stat``
    with ``Referer: https://dixy.ru/catalog/`` and ``X-Requested-With: XMLHttpRequest``.
  * **Empty-search fallback trap:** for zero-match queries (e.g.
    ``zzzxxyy99887766qqq``), ``listing-json.php`` still returns 30 fallback
    recommendation items in ``cards[]`` while setting
    ``externalResult[0].search_info.empty == True``. Those fallbacks must be
    suppressed and reported as ``count=0`` with ``info:no_results``.
  * **Klub Druzey Dixy (``status == "kdd"`` / badge ``"-15% по карте"``):**
    Dixy places the conditional loyalty-card price in ``priceSimple`` and the
    everyday non-card price in ``oldPriceSimple``. Everyday ``price_rub`` takes
    the non-card price (or ``None`` if card-only), ``card_price_rub`` keeps the
    conditional KDD price, and ``old_price_rub`` stays ``None``.
  * **Non-discounted ``oldPriceSimple``:** regular items set
    ``oldPriceSimple == priceSimple`` with ``crossPrice: false``; ``old_price_rub``
    is emitted only when strictly greater than ``price_rub``.
  * **Product cards:** ``/product/<slug>/`` embeds the full product JSON object
    in ``module.initElementData({...})`` plus ``<script type="application/ld+json">``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Pure URL/slug validation, Qrator wall detection, initElementData decoding and grocery normalization for dixy.ru.
# SCOPE: Pure parsing and normalization only; no browser, HTTP, cache or filesystem I/O.
# DEPENDS: mcp_core.kit, mcp_core.resilience; models_output; stdlib html,json,math,re,typing,urllib.parse.
# LINKS: M-DIXY; M-DIXY-PARSER; M-KIT; M-RESILIENCE; R-DIXY-CONNECTOR; R-NO-FABRICATION; R-INPUT-TRUST; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# extract_product_slug: Strictly validate a dixy.ru /product/<slug>/ URL or bare slug on PAGE_HOSTS.
# build_search_path: Build canonical /ajax/listing-json.php search path.
# build_card_path: Build safe /product/<slug>/ path from a validated slug only.
# build_card_page_url: Build canonical https://dixy.ru/product/<slug>/ URL.
# is_qrator_wall: Detect positive Qrator 403 Transaction ID or JS-challenge walls.
# extract_init_element_data: Brace-balanced extraction of module.initElementData({...}) from card HTML.
# extract_ld_json_product: Extract optional schema.org Product description/sku metadata from card HTML.
# parse_search_item: Normalize one Dixy listing card with strict KDD, OOS and weighted unit separation.
# parse_search_payload: Normalize a full listing-json response, suppressing empty-search fallback cards.
# parse_card_html: Parse card HTML and strictly verify returned slug matches requested_slug.
# END_MODULE_MAP

from __future__ import annotations

import html as html_lib
import json
import math
import re
import urllib.parse
from typing import Any

from mcp_core import resilience as R
from mcp_core.kit import on_bot_check_page, page_link

from dixy_connector.models_output import DixyCardResponse, DixySearchItemOut, DixySearchResponse

# START_BLOCK_HOSTS_AND_URLS
PAGE_HOSTS: tuple[str, ...] = ("dixy.ru", "www.dixy.ru")
ALLOWED_HOSTS: tuple[str, ...] = ("dixy.ru", "www.dixy.ru")
IMAGE_HOSTS: tuple[str, ...] = ("dixy.ru", "www.dixy.ru")
SITE_BASE = "https://dixy.ru"
HOME_URL = f"{SITE_BASE}/"
CATALOG_REFERRER = f"{SITE_BASE}/catalog/"

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f\u2060-\u206f\ufe00-\ufe0f]")
_CONTROL_OR_SPACE_RE = re.compile(r"[\x00-\x1f\x7f\u2060-\u206f\ufe00-\ufe0f\s]")
# Dixy product slugs are lowercase ASCII alphanumerics + hyphens/underscores (always containing a hyphen,
# e.g. 'moloko-domik-v-derevne-32-950ml-ultrapasterizovannoe-2000066819', 'banany-spelye-10e0074360').
_SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9_-]{1,198}[a-z0-9])$")
_CARD_PATH_RE = re.compile(r"^/product/([a-z0-9][a-z0-9_-]{1,198}[a-z0-9])/?$", re.I)
_WEIGHT_G_RE = re.compile(r"^\s*(\d+(?:[.,]\d+)?)\s*(г|гр|кг|g|kg)\b", re.I)
_KDD_BADGE_RE = re.compile(r"по карте|клуб\w*", re.I)
_CASHBACK_LABEL_RE = re.compile(r"к[еэ]шб[еэ]к|cashback|балл|бонус", re.I)
_QRATOR_WALL_RE = re.compile(r"__qrator|qrator_jsr|qauth_utm|forbidden\s+transaction\s+id:", re.I)
_LD_OPEN_RE = re.compile(r'<script\b[^>]*\btype=["\']application/ld\+json["\'][^>]*>', re.I)
_SCRIPT_CLOSE_RE = re.compile(r"</script\b", re.I)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_KG_UNITS = frozenset({"кг", "kg", "1 кг", "1 kg"})


def _strict_allowed_url(raw: str, hosts: tuple[str, ...]) -> urllib.parse.SplitResult | None:
    """Validate an HTTP(S) URL strictly: exact host, standard port, no userinfo/control/bad dots."""
    if _CONTROL_OR_SPACE_RE.search(raw) or "\\" in raw or ".." in raw or "%2e" in raw.lower():
        return None
    try:
        parts = urllib.parse.urlsplit(raw)
        if not parts.scheme:
            if "//" in raw:
                return None
            parts = urllib.parse.urlsplit("https://" + raw)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"}:
        return None
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        return None
    if ":" in parts.netloc and not parts.netloc.rsplit(":", 1)[1]:
        return None
    if (parts.scheme == "https" and port not in {None, 443}) or (parts.scheme == "http" and port not in {None, 80}):
        return None
    host_raw = parts.hostname or ""
    if not host_raw or host_raw.startswith(".") or host_raw.endswith(".") or ".." in host_raw:
        return None
    netloc_host = parts.netloc.split(":", 1)[0]
    if netloc_host.startswith(".") or netloc_host.endswith(".") or ".." in netloc_host:
        return None
    if host_raw.lower() not in {h.lower() for h in hosts}:
        return None
    return parts


# START_CONTRACT: extract_product_slug
# PURPOSE: Extract a validated Dixy product slug from a bare slug or strictly host-checked dixy.ru /product/<slug>/ URL.
# INPUTS: Caller-supplied string (bare hyphenated slug, /product/<slug>/ path, or dixy.ru / www.dixy.ru URL).
# OUTPUTS: Lowercase validated slug string, or None on malformed, off-host, non-standard port, userinfo or traversal input.
# SIDE_EFFECTS: None.
# END_CONTRACT: extract_product_slug
def extract_product_slug(raw: str) -> str | None:
    """Validate a Dixy product slug or ``https://dixy.ru/product/<slug>/`` URL."""
    if not isinstance(raw, str) or _CONTROL_RE.search(raw):
        return None
    cleaned = raw.strip()
    if not cleaned or _CONTROL_OR_SPACE_RE.search(cleaned) or ".." in cleaned or "%2e" in cleaned.lower():
        return None
    low = cleaned.lower()
    if "/" not in low and "." not in low and ":" not in low and "-" in low and _SLUG_RE.fullmatch(low):
        return low
    if cleaned.startswith("/") and not cleaned.startswith("//") and "\\" not in cleaned:
        try:
            path = urllib.parse.urlsplit(cleaned).path
        except ValueError:
            return None
    else:
        parts = _strict_allowed_url(cleaned, PAGE_HOSTS)
        if parts is None:
            return None
        path = parts.path
    match = _CARD_PATH_RE.fullmatch(path)
    if not match:
        return None
    slug = match.group(1).lower()
    return slug if "-" in slug else None


def build_search_path(query: str, *, page: int = 1, limit: int = 30) -> str:
    """Build the same-origin ``/ajax/listing-json.php`` search path."""
    q = urllib.parse.quote(query.strip(), safe="")
    return (
        f"/ajax/listing-json.php?block=product-list&sid=0&perPage={limit}&page={page}"
        f"&searchQuery={q}&getFullData&gl_filter=&useTracking=true&collect_stat"
    )


def build_card_path(slug: str) -> str:
    """Build the safe same-origin ``/product/<slug>/`` path from a validated slug only."""
    return f"/product/{slug}/"


def build_card_page_url(slug: str) -> str:
    """Build the canonical user-facing Dixy product URL."""
    return f"{SITE_BASE}/product/{slug}/"


# END_BLOCK_HOSTS_AND_URLS


# START_BLOCK_WALLS_AND_EXTRACTION
def is_qrator_wall(text: str, *, final_url: str = "", status: int = 200) -> bool:
    """Detect positive Qrator 403/401 blocks or JS-challenge pages."""
    if on_bot_check_page(final_url):
        return True
    head = (text or "")[:12_000]
    if status in (401, 403) and ("transaction id:" in head.lower() or "__qrator" in head.lower()):
        return True
    return bool(_QRATOR_WALL_RE.search(head))


def extract_init_element_data(html: str) -> dict[str, Any]:
    """Extract the balanced JSON object passed to ``module.initElementData({...})``."""
    marker = "initElementData("
    idx = (html or "").find(marker)
    if idx == -1:
        raise ValueError("dixy.ru product HTML missing module.initElementData(...) payload")
    start = html.find("{", idx + len(marker))
    if start == -1:
        raise ValueError("dixy.ru initElementData(...) has no opening JSON brace")
    depth = 0
    in_string = False
    escaped = False
    end = -1
    for pos in range(start, len(html)):
        ch = html[pos]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end = pos + 1
                break
    if end == -1:
        raise ValueError("dixy.ru initElementData(...) JSON object is truncated")
    try:
        data = json.loads(html[start:end])
    except json.JSONDecodeError as exc:
        raise ValueError(f"dixy.ru initElementData(...) is invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("dixy.ru initElementData(...) root is not a JSON object")
    return data


def extract_ld_json_product(html: str) -> dict[str, Any] | None:
    """Extract the first ``schema.org/Product`` JSON-LD object from card HTML linearly (O(N))."""
    source = html or ""
    pos = 0
    while True:
        open_match = _LD_OPEN_RE.search(source, pos)
        if not open_match:
            return None
        close_match = _SCRIPT_CLOSE_RE.search(source, open_match.end())
        if not close_match:
            return None
        body = source[open_match.end() : close_match.start()]
        pos = close_match.end()
        try:
            obj = json.loads(body)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and str(obj.get("@type") or "").lower() == "product":
            return obj


# END_BLOCK_WALLS_AND_EXTRACTION


# START_BLOCK_GROCERY_NORMALIZATION
def _clean_str(raw: Any) -> str | None:
    text = R.flatten_text(raw)
    if not text:
        return None
    return text


def _clean_html_text(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    unescaped = html_lib.unescape(html_lib.unescape(raw))
    stripped = _TAG_STRIP_RE.sub(" ", unescaped)
    cleaned = " ".join(stripped.split())
    return cleaned or None


def _parse_weight_grams(weight_text: str | None) -> int | None:
    if not weight_text:
        return None
    match = _WEIGHT_G_RE.match(weight_text)
    if not match:
        return None
    try:
        val = float(match.group(1).replace(",", "."))
    except ValueError:
        return None
    if not math.isfinite(val) or val <= 0:
        return None
    unit = match.group(2).lower()
    grams = round(val * 1000) if unit in {"кг", "kg"} else round(val)
    return grams if grams > 0 else None


def _parse_positive_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(str(raw).strip().replace(",", "."))
    except ValueError:
        return None
    return val if math.isfinite(val) and val > 0 else None


def _parse_availability(raw: dict[str, Any]) -> bool | None:
    can_buy = raw.get("canBuy")
    raw_amount = raw.get("amount")
    amount: float | None = None
    if isinstance(raw_amount, (int, float)) and not isinstance(raw_amount, bool) and math.isfinite(float(raw_amount)):
        amount = float(raw_amount)
    if can_buy is False:
        return False
    if amount is not None and amount <= 0:
        return False
    if can_buy is True:
        return True
    if amount is not None and amount > 0:
        return True
    return None


def _is_kdd_loyalty(raw: dict[str, Any]) -> tuple[bool, str | None]:
    status = str(raw.get("status") or "").strip().lower()
    raw_badges = raw.get("badges")
    badges: list[Any] = raw_badges if isinstance(raw_badges, list) else []
    promo_condition: str | None = None
    badge_is_kdd = False
    for badge in badges:
        if not isinstance(badge, dict):
            continue
        title = _clean_str(badge.get("title"))
        num = _clean_str(badge.get("num"))
        combined = " ".join(part for part in (num, title) if part)
        if title and _KDD_BADGE_RE.search(title) and not _CASHBACK_LABEL_RE.search(title):
            badge_is_kdd = True
            promo_condition = combined or title
            break
    if status == "kdd":
        return True, promo_condition or "по карте Клуба Друзей Дикси"
    if badge_is_kdd:
        return True, promo_condition
    return False, None


def _scalar_id(raw: Any) -> str | None:
    """Convert scalar string/int catalog ids without ever stringifying dict/list reprs."""
    if isinstance(raw, str):
        stripped = raw.strip()
        return stripped or None
    if isinstance(raw, int) and not isinstance(raw, bool):
        return str(raw)
    return None


def _parse_prices(
    raw: dict[str, Any],
    *,
    is_available: bool | None,
    is_weighted: bool | None,
    unit: str | None,
) -> tuple[float | None, float | None, int | None, float | None, str | None, float | None, str | None]:
    """Return ``(price_rub, old_price_rub, discount_percent, card_price_rub, promo_condition, unit_price_rub, unit_price_unit)``."""
    if is_available is False or raw.get("hidePrice") is True:
        return None, None, None, None, None, None, None

    raw_price = R.coerce_price(raw.get("priceSimple"))
    raw_old = R.coerce_price(raw.get("oldPriceSimple"))
    is_kdd, promo_condition = _is_kdd_loyalty(raw)

    price_rub: float | None
    old_price_rub: float | None = None
    discount_percent: int | None = None
    card_price_rub: float | None = None

    if is_kdd:
        # Klub Druzey Dixy (KDD): priceSimple is the conditional card price, oldPriceSimple is everyday.
        card_price_rub = raw_price
        price_rub = raw_old if raw_old is not None and (raw_price is None or raw_old > raw_price) else None
    else:
        price_rub = raw_price
        if price_rub is not None and raw_old is not None and raw_old > price_rub:
            old_price_rub = raw_old
            pct = round(((old_price_rub - price_rub) / old_price_rub) * 100)
            discount_percent = pct if pct > 0 else None

    # Weighted produce quotes per-1-kg ONLY when unit is explicitly kg (never disguise 100 g as 1 kg).
    unit_price_rub: float | None = None
    unit_price_unit: str | None = None
    unit_low = (unit or "").strip().lower()
    if is_weighted is True and price_rub is not None and unit_low in _KG_UNITS:
        unit_price_rub = price_rub
        unit_price_unit = "кг"

    return price_rub, old_price_rub, discount_percent, card_price_rub, promo_condition, unit_price_rub, unit_price_unit


def _parse_unit_fields(raw: dict[str, Any]) -> tuple[str | None, bool | None, str | None, int | None, float | None]:
    sym = _clean_str(raw.get("realSymbol") or raw.get("symbol"))
    variant = str(raw.get("variant") or "").strip().lower()
    is_weighted: bool | None = None
    if variant == "весовой" or (sym and sym.lower() == "кг"):
        is_weighted = True
    elif variant == "штучный" or (sym and sym.lower() == "шт"):
        is_weighted = False
    weight_text = _clean_str(raw.get("weight"))
    weight_g = _parse_weight_grams(weight_text)
    quantum = _parse_positive_float(raw.get("recQuantum") or raw.get("ratio")) if is_weighted is True else None
    return sym, is_weighted, weight_text, weight_g, quantum


def _slug_from_item(raw: dict[str, Any]) -> str:
    code = _clean_str(raw.get("code"))
    if code and _SLUG_RE.fullmatch(code.lower()) and "-" in code:
        return code.lower()
    url = raw.get("url")
    if isinstance(url, str):
        slug = extract_product_slug(url)
        if slug:
            return slug
    return ""


def _normalize_image(raw: dict[str, Any]) -> str | None:
    for key in ("detail_src", "src"):
        val = raw.get(key)
        if isinstance(val, str) and val.strip() and "img-product.webp" not in val:
            link = page_link(val, SITE_BASE, IMAGE_HOSTS)
            if link:
                return link
    return None


def parse_search_item(raw: dict[str, Any]) -> DixySearchItemOut:
    """Normalize one Dixy ``cards[]`` object onto ``DixySearchItemOut``."""
    slug = _slug_from_item(raw)
    is_available = _parse_availability(raw)
    unit, is_weighted, weight_text, weight_g, quantum = _parse_unit_fields(raw)
    price_rub, old_price, discount_pct, card_price, promo_cond, unit_price, unit_unit = _parse_prices(
        raw, is_available=is_available, is_weighted=is_weighted, unit=unit
    )
    xml_id = _clean_str(raw.get("xml_id"))
    catalog_id = _scalar_id(raw.get("id"))
    url = build_card_page_url(slug) if slug else (page_link(raw.get("url"), SITE_BASE, ALLOWED_HOSTS) or None)

    return DixySearchItemOut(
        product_id=slug or (xml_id or ""),
        xml_id=xml_id,
        catalog_id=catalog_id or None,
        title=_clean_str(raw.get("title")),
        price_rub=price_rub,
        old_price_rub=old_price,
        discount_percent=discount_pct,
        card_price_rub=card_price,
        promo_condition=promo_cond,
        unit_price_rub=unit_price,
        unit_price_unit=unit_unit,
        unit=unit,
        is_weighted=is_weighted,
        weight_text=weight_text,
        weight_g=weight_g,
        min_order_quantum=quantum,
        is_available=is_available,
        brand=_clean_str(raw.get("brand")),
        section=_clean_str(raw.get("section")),
        rating=R.coerce_rating(raw.get("rating") or raw.get("rating_listing")),
        url=url,
        image_url=_normalize_image(raw),
    )


def _is_empty_search_block(block: dict[str, Any]) -> bool:
    ext = block.get("externalResult")
    if isinstance(ext, list):
        for entry in ext:
            if isinstance(entry, dict):
                info = entry.get("search_info")
                if isinstance(info, dict) and info.get("empty") is True:
                    return True
    return False


def unwrap_listing_block(raw: Any) -> dict[str, Any]:
    """Unwrap Dixy's single-element listing array ``[{cards, pagenData, externalResult}]``."""
    if isinstance(raw, list):
        if not raw or not isinstance(raw[0], dict):
            raise ValueError("dixy.ru listing-json array is empty or non-object")
        return raw[0]
    if isinstance(raw, dict):
        return raw
    raise ValueError("dixy.ru listing-json response has unexpected root type")


def parse_search_payload(
    raw: Any,
    *,
    query: str,
    page: int,
    tier: str,
) -> tuple[DixySearchResponse, list[str]]:
    """Parse Dixy ``listing-json.php`` output, suppressing empty-search fallback recommendations."""
    block = unwrap_listing_block(raw)
    if _is_empty_search_block(block):
        resp = DixySearchResponse(
            query=query,
            page=page,
            total_results=0,
            total_pages=0,
            tier_used=tier,
            count=0,
            items=[],
        )
        return resp, R.bound_warnings(
            ["info:no_results: Dixy reported zero matches for this query (fallback recommendations suppressed)"]
        )

    cards_raw = block.get("cards")
    pagen = block.get("pagenData")
    if not isinstance(cards_raw, list) or not isinstance(pagen, dict):
        raise ValueError("dixy.ru listing-json payload missing cards[] or pagenData{}")

    total_results = R.coerce_int(pagen.get("element_count"))
    total_pages = R.coerce_int(pagen.get("pages_count"))

    if not cards_raw:
        if total_results == 0:
            resp = DixySearchResponse(
                query=query,
                page=page,
                total_results=0,
                total_pages=total_pages or 0,
                tier_used=tier,
                count=0,
                items=[],
            )
            return resp, R.bound_warnings(["info:no_results: Dixy returned zero matches for this query"])
        raise ValueError(f"dixy.ru listing-json returned zero cards despite element_count={total_results!r}")

    items = [parse_search_item(c) for c in cards_raw if isinstance(c, dict)]
    if not items:
        raise ValueError("dixy.ru cards[] contained no item objects")

    warnings: list[str] = []
    warnings.extend(R.validate_items([it.model_dump() for it in items], require_title=True, absent_price=None))

    in_stock_items = [it for it in items if it.is_available is not False]
    card_only_items = [it for it in in_stock_items if it.price_rub is None and it.card_price_rub is not None]
    everyday_candidates = [it for it in in_stock_items if not (it.price_rub is None and it.card_price_rub is not None)]

    if not in_stock_items:
        warnings.append("info:all_out_of_stock: every returned item is out of stock; prices cleared to null")
    else:
        if card_only_items:
            warnings.append(
                f"info:card_price_only: {len(card_only_items)}/{len(in_stock_items)} in-stock item(s) show only a "
                "Klub Druzey Dixy card price; price_rub kept null"
            )
        if everyday_candidates and not any(it.price_rub is not None for it in everyday_candidates):
            warnings.append("no_prices_on_page")

    resp = DixySearchResponse(
        query=query,
        page=page,
        total_results=total_results,
        total_pages=total_pages,
        tier_used=tier,
        count=len(items),
        items=items,
    )
    return resp, R.bound_warnings(warnings)


def parse_card_html(
    html: str,
    *,
    requested_slug: str,
    tier: str,
) -> tuple[DixyCardResponse, list[str], dict[str, Any]]:
    """Parse Dixy product card HTML, enforcing strict ``requested_slug == code`` verification."""
    data = extract_init_element_data(html)
    returned_slug = _slug_from_item(data)
    if returned_slug.lower() != requested_slug.lower():
        raise ValueError(f"dixy.ru card slug mismatch: requested {requested_slug!r}, got {returned_slug!r}")

    ld_obj = extract_ld_json_product(html)
    description = _clean_html_text(ld_obj.get("description")) if isinstance(ld_obj, dict) else None

    title = _clean_str(data.get("title")) or (_clean_str(ld_obj.get("name")) if isinstance(ld_obj, dict) else None)
    is_available = _parse_availability(data)
    unit, is_weighted, weight_text, weight_g, quantum = _parse_unit_fields(data)
    price_rub, old_price, discount_pct, card_price, promo_cond, unit_price, unit_unit = _parse_prices(
        data, is_available=is_available, is_weighted=is_weighted, unit=unit
    )
    xml_id = _clean_str(data.get("xml_id")) or (_clean_str(ld_obj.get("sku")) if isinstance(ld_obj, dict) else None)
    catalog_id = _scalar_id(data.get("id"))

    card = DixyCardResponse(
        product_id=returned_slug,
        xml_id=xml_id,
        catalog_id=catalog_id or None,
        title=title,
        price_rub=price_rub,
        old_price_rub=old_price,
        discount_percent=discount_pct,
        card_price_rub=card_price,
        promo_condition=promo_cond,
        unit_price_rub=unit_price,
        unit_price_unit=unit_unit,
        unit=unit,
        is_weighted=is_weighted,
        weight_text=weight_text,
        weight_g=weight_g,
        min_order_quantum=quantum,
        is_available=is_available,
        stock_text=_clean_str(data.get("isEnoughText")),
        brand=_clean_str(data.get("brand")),
        section=_clean_str(data.get("section")),
        description=description,
        rating=R.coerce_rating(data.get("rating") or data.get("rating_listing")),
        url=build_card_page_url(returned_slug),
        image_url=_normalize_image(data),
        tier_used=tier,
    )

    warnings: list[str] = []
    if not title:
        warnings.append("title_missing: parsed dixy.ru card has no product title")
    if is_available is False:
        warnings.append("info:out_of_stock: product is out of stock on dixy.ru; price_rub cleared to null")
    elif price_rub is None:
        if card_price is not None:
            warnings.append(
                "info:card_price_only: card exposes only a conditional Klub Druzey Dixy price; price_rub kept null"
            )
        else:
            warnings.append("in_stock_no_price: in-stock dixy.ru card carries no readable everyday price")
    else:
        warnings.extend(R.validate_offer(card.model_dump(exclude={"meta"}), require_title=True))

    return card, R.bound_warnings(warnings), data


# END_BLOCK_GROCERY_NORMALIZATION
