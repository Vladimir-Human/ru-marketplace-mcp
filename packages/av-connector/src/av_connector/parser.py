"""Pure URL/ID validation, Nuxt 3 payload decoding and grocery normalization for Azbuka Vkusa (av.ru).

Zero network, browser, cache or filesystem I/O lives in this module.

Live observations captured 2026-12-04 (https://av.ru):
  * Search pages ``/search?freeText=<query>&sort=<sort>&page=<zero_based>``
    embed the full catalog search block inside ``#__NUXT_DATA__`` (Nuxt 3
    devalue array) under ``data["catalog-/search"]`` with ``results[]`` and
    ``pagination``.
  * Product cards answer same-origin SAP Commerce OCC JSON at
    ``/occ/api/products/<code>`` (HTTP 404 ``UnknownIdentifierException`` on
    missing codes). Buyer ``reviews[]`` carry usernames/userPKs and are never
    read or exposed (R-NO-PERSONAL-DATA).
  * Product codes are 4..12 digits and MAY have leading zeros (e.g. ``022975``,
    ``030612``) — preserved verbatim as strings.
  * Out-of-stock items (``stockData.status.code == "outOfStock"`` or
    ``stockLevel == 0``) still carry stale ``priceData.price`` upstream (e.g.
    ``418105`` carries ``price: 110`` while ``outOfStock``) — cleared to ``None``
    along with ``old_price_rub``, ``unit_price_rub`` and ``discount_percent``.
  * Weighted items (``WEIGHT`` / ``PIECE_WEIGHT``) carry ``priceData.price``
    for ``unitSummary.formattedUnit`` (e.g. ``238 ₽`` for ``200 г``) alongside
    ``priceData.pricePerWeight`` per ``1 кг`` (e.g. ``1190 ₽/кг``).
"""
# START_MODULE_CONTRACT
# PURPOSE: Pure URL/SKU validation, ServicePipe detection, Nuxt 3 decoding and grocery price normalization for av.ru.
# SCOPE: Pure parsing and normalization only; no browser, HTTP, cache or filesystem I/O.
# DEPENDS: mcp_core.kit, mcp_core.resilience; models_output; stdlib json,math,re,typing,urllib.parse.
# LINKS: M-AV; M-AV-PARSER; M-KIT; M-RESILIENCE; R-AV-CONNECTOR; R-NO-FABRICATION; R-INPUT-TRUST; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# extract_product_id: Strictly validate bare numeric codes (preserving leading zeros) or PAGE_HOSTS /i/<code> URLs.
# build_search_path: Build canonical /search?freeText=... path with validated sort and 0-based page.
# build_card_api_path: Build safe /occ/api/products/<code> path from validated digits only.
# build_card_page_url: Build canonical https://av.ru/i/<code>/ URL.
# is_servicepipe_wall: Detect positive ServicePipe JS loader / /xpvnsulc/ / /exhkqyad / HTTP 450 VPN wall.
# decode_nuxt_payload: Resolve Nuxt 3 devalue compact array format safely.
# extract_search_block_from_html: Extract and decode catalog-/search payload from SSR HTML.
# parse_search_item: Normalize one av.ru search result with strict OOS, loyalty and weight separation.
# parse_search_payload: Normalize a full search block, handling empty, all-OOS, card-only and drift states.
# parse_card_payload: Normalize one OCC product card, enforcing strict requested_id == code match.
# END_MODULE_MAP

from __future__ import annotations

import json
import math
import re
import urllib.parse
from typing import Any

from mcp_core import resilience as R
from mcp_core.kit import on_bot_check_page, page_link

from av_connector.models_output import AvCardResponse, AvSearchItemOut, AvSearchResponse

# START_BLOCK_HOSTS_AND_URLS
PAGE_HOSTS: tuple[str, ...] = ("av.ru", "www.av.ru")
ALLOWED_HOSTS: tuple[str, ...] = ("av.ru", "www.av.ru")
IMAGE_HOSTS: tuple[str, ...] = ("images.av.ru", "av.ru", "www.av.ru")
SITE_BASE = "https://av.ru"
HOME_URL = f"{SITE_BASE}/"

SORT_MAP: dict[str, str] = {
    "popular": "acbestseller",
    "price_asc": "price-asc",
    "price_desc": "price-desc",
    "new": "onlineDate",
}

_BARE_CODE_RE = re.compile(r"^\d{4,12}$")
_CARD_PATH_RE = re.compile(r"^/i/(\d{4,12})/?$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f\u2060-\u206f\ufe00-\ufe0f]")
_CONTROL_OR_SPACE_RE = re.compile(r"[\x00-\x1f\x7f\u2060-\u206f\ufe00-\ufe0f\s]")
_NUXT_OPEN_RE = re.compile(r'<script\b[^>]*\bid=["\']__NUXT_DATA__["\'][^>]*>', re.I)
_SCRIPT_CLOSE_RE = re.compile(r"</script\b", re.I)
_SERVICEPIPE_RE = re.compile(
    r"servicepipe\.tech|js-challenge-loader|id_spinner|/exhkqyad|/xpvnsulc/|"
    r"разверните картинку правильно|кажется,\s*вы используете vpn",
    re.I,
)
_LOYALTY_PRICE_KEYS: tuple[str, ...] = (
    "vkusomaniaPrice",
    "loyaltyPrice",
    "cardPrice",
    "clubPrice",
    "priceWithCard",
    "memberPrice",
)
_CARD_ONLY_LABEL_RE = re.compile(r"вкусоман|по карте|клубн", re.I)
_CASHBACK_LABEL_RE = re.compile(r"к[еэ]шб[еэ]к|cashback|балл|бонус", re.I)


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
    # Reject empty, leading/trailing dot, or consecutive dots in raw host before normalizing.
    if not host_raw or host_raw.startswith(".") or host_raw.endswith(".") or ".." in host_raw:
        return None
    # Also inspect raw netloc host slice (urlsplit strips nothing from trailing dots, double-check netloc).
    netloc_host = parts.netloc.split(":", 1)[0]
    if netloc_host.startswith(".") or netloc_host.endswith(".") or ".." in netloc_host:
        return None
    if host_raw.lower() not in {h.lower() for h in hosts}:
        return None
    return parts


# START_CONTRACT: extract_product_id
# PURPOSE: Extract a validated numeric av.ru product code (preserving leading zeros) from bare code or PAGE_HOSTS URL.
# INPUTS: Caller-supplied string (bare 4..12 digits, /i/<code>/ path, or av.ru / www.av.ru URL).
# OUTPUTS: Validated digit string (4..12 digits) or None on malformed, off-host, non-standard port, userinfo or traversal input.
# SIDE_EFFECTS: None.
# END_CONTRACT: extract_product_id
def extract_product_id(raw: str) -> str | None:
    """Validate an av.ru product code or ``https://av.ru/i/<code>/`` URL."""
    if not isinstance(raw, str) or _CONTROL_RE.search(raw):
        return None
    cleaned = raw.strip()
    if not cleaned or _CONTROL_OR_SPACE_RE.search(cleaned) or ".." in cleaned or "%2e" in cleaned.lower():
        return None
    if _BARE_CODE_RE.fullmatch(cleaned):
        return cleaned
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
    return match.group(1) if match else None


def build_search_path(query: str, *, page: int = 1, sort: str = "popular") -> str:
    """Build the same-origin search path for ``av.ru``."""
    params: dict[str, str] = {"freeText": query.strip()}
    upstream_sort = SORT_MAP.get(sort, "acbestseller")
    if upstream_sort != "acbestseller":
        params["sort"] = upstream_sort
    if page > 1:
        params["page"] = str(page - 1)
    return f"/search?{urllib.parse.urlencode(params)}"


def build_card_api_path(product_id: str) -> str:
    """Build the safe same-origin OCC JSON card path from validated digits only."""
    return f"/occ/api/products/{product_id}"


def build_card_page_url(product_id: str) -> str:
    """Build the canonical user-facing av.ru product URL."""
    return f"{SITE_BASE}/i/{product_id}/"


# END_BLOCK_HOSTS_AND_URLS


# START_BLOCK_WALLS_AND_NUXT
def is_servicepipe_wall(text: str, *, final_url: str = "", status: int = 200) -> bool:
    """Detect positive ServicePipe JS challenge, /xpvnsulc/, /exhkqyad or HTTP 450 VPN wall."""
    if status == 450:
        return True
    if on_bot_check_page(final_url) or "/exhkqyad" in (final_url or "").lower():
        return True
    if not text:
        return False
    return bool(_SERVICEPIPE_RE.search(text[:20_000]))


def decode_nuxt_payload(raw_list: list[Any], *, max_depth: int = 40) -> Any:
    """Decode Nuxt 3 devalue compact array payloads safely with cycle and depth guards."""
    if not isinstance(raw_list, list) or not raw_list:
        raise ValueError("empty or non-list __NUXT_DATA__ payload")
    memo: dict[int, Any] = {}
    in_progress: set[int] = set()

    def _resolve(val: Any, depth: int) -> Any:
        if depth > max_depth:
            return None
        if isinstance(val, int) and not isinstance(val, bool) and 0 <= val < len(raw_list):
            if val in in_progress:
                return None
            if val in memo:
                return memo[val]
            in_progress.add(val)
            try:
                item = raw_list[val]
                if (
                    isinstance(item, list)
                    and len(item) == 2
                    and item[0] in {"Reactive", "ShallowReactive", "Ref", "ShallowRef"}
                ):
                    resolved = _resolve(item[1], depth + 1)
                    memo[val] = resolved
                    return resolved
                if isinstance(item, list) and len(item) == 2 and item[0] == "Set":
                    resolved = [_resolve(x, depth + 1) for x in item[1]] if isinstance(item[1], list) else []
                    memo[val] = resolved
                    return resolved
                if isinstance(item, list):
                    out_list: list[Any] = []
                    memo[val] = out_list
                    out_list.extend(_resolve(x, depth + 1) for x in item)
                    return out_list
                if isinstance(item, dict):
                    out_dict: dict[str, Any] = {}
                    memo[val] = out_dict
                    for k, v in item.items():
                        out_dict[str(k)] = _resolve(v, depth + 1)
                    return out_dict
                memo[val] = item
                return item
            finally:
                in_progress.discard(val)
        return val

    return _resolve(0, 0)


def extract_search_block_from_html(html: str) -> dict[str, Any]:
    """Extract and decode ``catalog-/search`` from rendered/SSR av.ru search HTML linearly (O(N))."""
    source = html or ""
    open_match = _NUXT_OPEN_RE.search(source)
    if not open_match:
        raise ValueError("av.ru search HTML missing #__NUXT_DATA__ script block")
    close_match = _SCRIPT_CLOSE_RE.search(source, open_match.end())
    if not close_match:
        raise ValueError("av.ru search HTML #__NUXT_DATA__ script tag is unclosed")
    try:
        raw_payload = json.loads(source[open_match.end() : close_match.start()])
    except json.JSONDecodeError as exc:
        raise ValueError(f"av.ru #__NUXT_DATA__ is not valid JSON: {exc}") from exc
    if not isinstance(raw_payload, list):
        raise ValueError("av.ru #__NUXT_DATA__ root is not a list")
    decoded = decode_nuxt_payload(raw_payload)
    if not isinstance(decoded, dict):
        raise ValueError("decoded av.ru Nuxt payload is not an object")
    data = decoded.get("data")
    if not isinstance(data, dict):
        raise ValueError("decoded av.ru Nuxt payload missing data mapping")
    for key, val in data.items():
        if not isinstance(key, str) or "search" not in key.lower():
            continue
        candidate = val[0] if isinstance(val, list) and val and isinstance(val[0], dict) else val
        if isinstance(candidate, dict) and "results" in candidate and "pagination" in candidate:
            return candidate
    for val in data.values():
        candidate = val[0] if isinstance(val, list) and val and isinstance(val[0], dict) else val
        if isinstance(candidate, dict) and "results" in candidate and "pagination" in candidate:
            return candidate
    raise ValueError("decoded av.ru Nuxt data missing catalog search results/pagination block")


# END_BLOCK_WALLS_AND_NUXT


# START_BLOCK_GROCERY_NORMALIZATION
def _clean_str(raw: Any) -> str | None:
    text = R.flatten_text(raw)
    return text if text else None


def _scalar_str(raw: Any) -> str:
    """Convert scalar string/int identifiers without ever stringifying dict/list reprs."""
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, int) and not isinstance(raw, bool):
        return str(raw)
    return ""


def _normalize_image(images: Any) -> str | None:
    if not isinstance(images, list):
        return None
    for img in images:
        if isinstance(img, dict):
            url = page_link(img.get("url"), "https://images.av.ru", IMAGE_HOSTS)
            if url:
                return url
    return None


def _parse_availability(raw: dict[str, Any]) -> tuple[bool | None, int | None]:
    stock = raw.get("stockData")
    stock_level: int | None = None
    status_code = ""
    if isinstance(stock, dict):
        raw_lvl = stock.get("stockLevel")
        if isinstance(raw_lvl, (int, float)) and not isinstance(raw_lvl, bool) and math.isfinite(float(raw_lvl)):
            stock_level = int(raw_lvl)
        st = stock.get("status")
        if isinstance(st, dict) and isinstance(st.get("code"), str):
            status_code = st["code"].strip().lower()
    if raw.get("active") is False or raw.get("purchasable") is False:
        return False, stock_level
    if status_code == "outofstock" or (stock_level is not None and stock_level <= 0):
        return False, stock_level
    if status_code == "instock":
        return True, stock_level
    if raw.get("purchasable") is True:
        return True, stock_level
    return None, stock_level


def _parse_unit_fields(raw: dict[str, Any]) -> tuple[bool | None, str | None, int | None, int | None]:
    unit_summary = raw.get("unitSummary")
    if not isinstance(unit_summary, dict):
        return None, None, None, None
    ptype = str(unit_summary.get("productType") or "").strip().upper()
    is_weighted: bool | None = None
    if ptype in {"WEIGHT", "PIECE_WEIGHT"}:
        is_weighted = True
    elif ptype == "PIECE":
        is_weighted = False
    package_text = _clean_str(unit_summary.get("formattedUnit"))
    std_w = R.coerce_int(unit_summary.get("standardWeight"))
    weight_g = std_w if (std_w is not None and std_w > 0) else None
    step_w = R.coerce_int(unit_summary.get("weightStep"))
    weight_step_g = step_w if (step_w is not None and step_w > 0) else None
    return is_weighted, package_text, weight_g, weight_step_g


def _parse_prices(
    raw: dict[str, Any],
    *,
    is_available: bool | None,
    is_weighted: bool | None,
    weight_g: int | None,
) -> tuple[float | None, float | None, int | None, float | None, float | None, str | None]:
    """Return ``(price_rub, old_price_rub, discount_percent, card_price_rub, unit_price_rub, unit_price_unit)``."""
    # OOS or hidden price -> clear all prices and stale promos strictly to None (never 0).
    if is_available is False:
        return None, None, None, None, None, None
    restrictions = raw.get("sellingRestrictionData")
    if isinstance(restrictions, dict) and restrictions.get("hidePrice") is True:
        return None, None, None, None, None, None

    pd = raw.get("priceData")
    if not isinstance(pd, dict):
        return None, None, None, None, None, None

    card_price: float | None = None
    for key in _LOYALTY_PRICE_KEYS:
        cand = R.coerce_price(pd.get(key))
        if cand is not None:
            card_price = cand
            break

    price_rub = R.coerce_price(pd.get("price"))
    raw_price = price_rub
    old_price = R.coerce_price(pd.get("oldPrice"))
    labels = _parse_labels(raw)
    has_card_label = any(_CARD_ONLY_LABEL_RE.search(lb) and not _CASHBACK_LABEL_RE.search(lb) for lb in labels)

    # Separate conditional Vkusomania/loyalty card prices from everyday prices.
    if pd.get("isLoyaltyOnly") is True or pd.get("vkusomaniaOnly") is True:
        if card_price is None and price_rub is not None:
            card_price = price_rub
        price_rub = None
        old_price = None
    elif has_card_label and card_price is None and price_rub is not None:
        card_price = price_rub
        price_rub = old_price if old_price is not None and old_price > card_price else None
        old_price = None

    if price_rub is None or old_price is None or old_price <= price_rub:
        old_price = None

    discount_percent: int | None = None
    if price_rub is not None and old_price is not None and old_price > price_rub:
        pct = round(((old_price - price_rub) / old_price) * 100)
        discount_percent = pct if pct > 0 else None

    # Per-kg unit price: av.ru reports pricePerWeight strictly per 1 kg for weighted goods.
    # Never copy a 100g/200g pack price or a conditional loyalty price as everyday 1 kg rate.
    unit_price_rub: float | None = None
    unit_price_unit: str | None = None
    if price_rub is not None and price_rub == raw_price:
        ppw = R.coerce_price(pd.get("pricePerWeight"))
        if ppw is not None:
            unit_price_rub = ppw
            unit_price_unit = "кг"
        elif is_weighted is True and weight_g == 1000:
            unit_price_rub = price_rub
            unit_price_unit = "кг"

    return price_rub, old_price, discount_percent, card_price, unit_price_rub, unit_price_unit


def _parse_labels(raw: dict[str, Any]) -> list[str]:
    labels_raw = raw.get("labelsData")
    if not isinstance(labels_raw, list):
        return []
    out: list[str] = []
    for item in labels_raw:
        if isinstance(item, dict):
            txt = _clean_str(item.get("text"))
            if txt and txt not in out:
                out.append(txt)
    return out


def _parse_reviews_summary(raw: dict[str, Any]) -> tuple[float | None, int | None]:
    rs = raw.get("reviewSummary")
    if not isinstance(rs, dict):
        return None, None
    count = R.coerce_int(rs.get("numberOfReviews"))
    rating = R.coerce_rating(rs.get("averageRating"))
    if count == 0:
        rating = None
    return rating, count


def parse_search_item(raw: dict[str, Any]) -> AvSearchItemOut:
    """Normalize one ``av.ru`` search result item onto ``AvSearchItemOut``."""
    code = _scalar_str(raw.get("code"))
    is_available, _stock_level = _parse_availability(raw)
    is_weighted, package_text, weight_g, weight_step_g = _parse_unit_fields(raw)
    price_rub, old_price, discount_pct, card_price, unit_price, unit_unit = _parse_prices(
        raw, is_available=is_available, is_weighted=is_weighted, weight_g=weight_g
    )
    rating, review_count = _parse_reviews_summary(raw)
    raw_url = raw.get("url")
    norm_url = page_link(raw_url, SITE_BASE, ALLOWED_HOSTS) if isinstance(raw_url, str) and raw_url.strip() else ""
    if not norm_url and _BARE_CODE_RE.fullmatch(code):
        norm_url = build_card_page_url(code)

    return AvSearchItemOut(
        product_id=code,
        title=_clean_str(raw.get("name")),
        price_rub=price_rub,
        old_price_rub=old_price,
        discount_percent=discount_pct,
        card_price_rub=card_price,
        unit_price_rub=unit_price,
        unit_price_unit=unit_unit,
        is_weighted=is_weighted,
        package_text=package_text,
        weight_g=weight_g,
        weight_step_g=weight_step_g,
        is_available=is_available,
        rating=rating,
        review_count=review_count,
        labels=_parse_labels(raw),
        url=norm_url or None,
        image_url=_normalize_image(raw.get("images")),
    )


def parse_search_payload(
    block: dict[str, Any],
    *,
    query: str,
    page: int,
    sort: str,
    tier: str,
) -> tuple[AvSearchResponse, list[str]]:
    """Parse an av.ru ``catalog-/search`` dict into ``AvSearchResponse`` and bounded warnings."""
    if not isinstance(block, dict):
        raise ValueError("av.ru search payload must be a JSON object")
    results = block.get("results")
    pagination = block.get("pagination")
    if not isinstance(results, list) or not isinstance(pagination, dict):
        raise ValueError("av.ru search payload missing results[] or pagination{}")

    total_results = R.coerce_int(pagination.get("totalNumberOfResults"))
    total_pages = R.coerce_int(pagination.get("numberOfPages"))

    if not results:
        if total_results == 0:
            resp = AvSearchResponse(
                query=query,
                page=page,
                sort=sort,
                total_results=0,
                total_pages=total_pages or 0,
                tier_used=tier,
                count=0,
                items=[],
            )
            return resp, R.bound_warnings(["info:no_results: Azbuka Vkusa reported zero matches for this query"])
        raise ValueError(f"av.ru search returned zero items despite totalNumberOfResults={total_results!r}")

    items = [parse_search_item(it) for it in results if isinstance(it, dict)]
    if not items:
        raise ValueError("av.ru search results[] contained no item objects")

    warnings: list[str] = []
    # Validate titles and field sanity across every item (including OOS).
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
                "conditional Vkusomania card price; price_rub kept null"
            )
        if everyday_candidates and not any(it.price_rub is not None for it in everyday_candidates):
            warnings.append("no_prices_on_page")

    resp = AvSearchResponse(
        query=query,
        page=page,
        sort=sort,
        total_results=total_results,
        total_pages=total_pages,
        tier_used=tier,
        count=len(items),
        items=items,
    )
    return resp, R.bound_warnings(warnings)


def parse_card_payload(
    data: dict[str, Any],
    *,
    requested_id: str,
    tier: str,
) -> tuple[AvCardResponse, list[str]]:
    """Parse an av.ru ``/occ/api/products/<code>`` JSON card, enforcing strict SKU match."""
    if not isinstance(data, dict):
        raise ValueError("av.ru card payload must be a JSON object")
    returned_code = _scalar_str(data.get("code"))
    if returned_code != requested_id:
        raise ValueError(f"av.ru card code mismatch: requested {requested_id!r}, got {returned_code!r}")

    title = _clean_str(data.get("name"))
    is_available, stock_level = _parse_availability(data)
    is_weighted, package_text, weight_g, weight_step_g = _parse_unit_fields(data)
    price_rub, old_price, discount_pct, card_price, unit_price, unit_unit = _parse_prices(
        data, is_available=is_available, is_weighted=is_weighted, weight_g=weight_g
    )
    rating, review_count = _parse_reviews_summary(data)

    brand = _clean_str(data["brandData"].get("name")) if isinstance(data.get("brandData"), dict) else None
    country = _clean_str(data["countryData"].get("name")) if isinstance(data.get("countryData"), dict) else None
    manufacturer = (
        _clean_str(data["manufacturerData"].get("name")) if isinstance(data.get("manufacturerData"), dict) else None
    )

    categories: list[str] = []
    if isinstance(data.get("breadcrumbs"), list):
        for bc in data["breadcrumbs"]:
            if isinstance(bc, dict):
                nm = _clean_str(bc.get("name"))
                if nm and nm not in categories:
                    categories.append(nm)
    elif isinstance(data.get("analytics"), dict) and isinstance(data["analytics"].get("categories"), list):
        categories = [c for raw_c in data["analytics"]["categories"] if (c := _clean_str(raw_c))]

    raw_url = data.get("url")
    canonical = page_link(raw_url, SITE_BASE, ALLOWED_HOSTS) if isinstance(raw_url, str) and raw_url.strip() else ""
    if not canonical:
        canonical = build_card_page_url(requested_id)

    card = AvCardResponse(
        product_id=returned_code,
        title=title,
        price_rub=price_rub,
        old_price_rub=old_price,
        discount_percent=discount_pct,
        card_price_rub=card_price,
        unit_price_rub=unit_price,
        unit_price_unit=unit_unit,
        is_weighted=is_weighted,
        package_text=package_text,
        weight_g=weight_g,
        weight_step_g=weight_step_g,
        is_available=is_available,
        stock_level=stock_level,
        brand=brand,
        country=country,
        manufacturer=manufacturer,
        categories=categories,
        description=_clean_str(data.get("description")),
        rating=rating,
        review_count=review_count,
        labels=_parse_labels(data),
        url=canonical,
        image_url=_normalize_image(data.get("images")),
        tier_used=tier,
    )

    warnings: list[str] = []
    if not title:
        warnings.append("title_missing: parsed av.ru card has no product name")
    if is_available is False:
        warnings.append("info:out_of_stock: product is out of stock on av.ru; price_rub cleared to null")
    elif price_rub is None:
        if card_price is not None:
            warnings.append(
                "info:card_price_only: card exposes only a conditional Vkusomania card price; price_rub kept null"
            )
        else:
            warnings.append("in_stock_no_price: in-stock av.ru card carries no readable everyday price")
    else:
        warnings.extend(R.validate_offer(card.model_dump(exclude={"meta"}), require_title=True))

    return card, R.bound_warnings(warnings)


# END_BLOCK_GROCERY_NORMALIZATION
