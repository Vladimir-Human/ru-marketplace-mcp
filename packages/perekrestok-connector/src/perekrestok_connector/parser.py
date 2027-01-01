"""Pure URL/PLU validation, ServicePipe detection, and JSON parser for Perekrestok (perekrestok.ru).

Zero network, browser, filesystem, or environment I/O lives in this module.
All numeric/price coercion is overflow-safe and enforces ``R-NO-FABRICATION``:
missing, zero, out-of-stock, or conditional-only prices become ``None`` (never ``0``).

Live observations captured 2026-12-04 (www.perekrestok.ru via Chrome CDP):
  * Same-origin JSON API inside an authenticated Chrome session:
      - Search: ``POST /api/customer/1.4.1.0/catalog/product/feed``
      - Card:   ``GET  /api/customer/1.4.1.0/catalog/product/plu<plu>``
  * All prices in ``priceTag`` (``price``, ``grossPrice``,
    ``unitPriceWithConditionalDiscount``) are integer **kopecks** (``9999`` -> ``99.99`` RUB).
  * ``rating`` is an integer on the ``0..500`` scale (``494`` -> ``4.94``).
  * Weighted goods carry ``masterData.unit == 2``, ``unitName == "кг"``,
    ``weight == null``, and ordering step ``quantum`` in grams (e.g. ``500`` for
    bananas priced at ``159.99`` per 1 kg, or ``100`` for loose cheese priced per 1 kg).
  * Missing PLUs return HTTP ``404`` with ``{"content": null, "error": {"code": "NOT_FOUND_HTTP_EXCEPTION"}}``.
  * ``bestProductReview`` / ``bestReview`` can carry reviewer usernames and are
    strictly ignored (``R-NO-PERSONAL-DATA``); ``potentialPointsForOrangeCard``
    and ``medianPrice`` are never promoted into ``price_rub``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Pure PLU/URL validation, ServicePipe detection and customer API parsing with distinct sale and restricted prices.
# KEYWORDS: trace clearance, repeated headings, clipped warnings, display values, disputed labels, priceTag, grossPrice, discountMinimumAmount.
# SCOPE: Pure parsing and validation only; no browser, HTTP, cache, env or filesystem I/O.
# DEPENDS: mcp_core.kit, mcp_core.resilience, mcp_core.text_norm; models_output; stdlib math,re,typing,urllib.parse.
# LINKS: M-PEREKRESTOK; M-PEREKRESTOK-PARSER; M-KIT; M-RESILIENCE; R-PEREKRESTOK-CONNECTOR; R-NO-FABRICATION; R-INPUT-TRUST; R-NO-PERSONAL-DATA.
#        M-TEXT-NORM; R-GROCERY-ADVISOR.evidence; R-GROCERY-ADVISOR.exclusions.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# extract_product_id: Validate positive 2..12-digit PLU or PAGE_HOSTS perekrestok.ru product URL.
# build_card_url: Rebuild canonical https://www.perekrestok.ru/product/<slug>--<plu> URL from validated inputs.
# build_search_body: Build bounded POST /catalog/product/feed request body for query/page/limit/sort.
# is_servicepipe_wall: Detect positive ServicePipe /xpvnsulc/, ?oirutpspca= or JS-loader HTML walls.
# is_not_found_payload: Detect upstream NOT_FOUND_HTTP_EXCEPTION JSON payloads.
# _has_discount_restriction: Ignore waived codes without erasing independent conditions.
# resolve_price_tag: Separate everyday, old and restricted prices in both priceTag layouts; clear on OOS.
# parse_master_data: Resolve unit ('шт'/'кг'/'100 г'), is_weighted, weight_g, volume_ml and package_text.
# parse_search_feed: Parse /catalog/product/feed JSON into (items, has_next_page).
# _extract_brand_and_features: Bound native rows, retain repeated risks, and omit conflicting product claims.
# parse_card_payload: Parse /catalog/product/plu<plu> JSON into (PerekrestokCardResponse, warnings).
# END_MODULE_MAP

from __future__ import annotations

import math
import re
import urllib.parse
from typing import Any

from mcp_core import resilience as R
from mcp_core.kit import on_bot_check_page, page_link, url_on_hosts
from mcp_core.text_norm import normalize_text

from perekrestok_connector.models_output import PerekrestokCardResponse, PerekrestokSearchItemOut

# START_BLOCK_HOSTS_AND_URLS
ALLOWED_HOSTS: tuple[str, ...] = ("perekrestok.ru", "www.perekrestok.ru", "api.perekrestok.ru")
PAGE_HOSTS: tuple[str, ...] = ("www.perekrestok.ru", "perekrestok.ru")
IMAGE_HOSTS: tuple[str, ...] = (
    "tsx.x5static.net",
    "catalog-images.x5static.net",
    "cdn-img.perekrestok.ru",
    "www.perekrestok.ru",
    "perekrestok.ru",
)
SITE_BASE = "https://www.perekrestok.ru"
HOME_URL = f"{SITE_BASE}/"
API_BASE = f"{SITE_BASE}/api/customer/1.4.1.0"
FEED_URL = f"{API_BASE}/catalog/product/feed"

SORT_MAP: dict[str, tuple[str, str]] = {
    "relevance": ("relevance", "desc"),
    "price_asc": ("price", "asc"),
    "price_desc": ("price", "desc"),
    "rating": ("rating", "desc"),
    "discount": ("discount", "desc"),
}

_PLU_DIGITS = r"[1-9]\d{1,11}"
_SAFE_SLUG = r"(?:[A-Za-z0-9_-]{1,200})?"
_BARE_PLU_RE = re.compile(rf"^{_PLU_DIGITS}$")
_PAGE_PRODUCT_RE = re.compile(rf"^/product/{_SAFE_SLUG}--({_PLU_DIGITS})/?$", re.I)
_LEGACY_CAT_RE = re.compile(rf"^/cat/\d{{1,10}}/p/(?:[A-Za-z0-9_-]{{1,200}}-)?({_PLU_DIGITS})/?$", re.I)
_API_PRODUCT_RE = re.compile(rf"^/api/customer/[0-9.]{{1,20}}/catalog/product/plu({_PLU_DIGITS})/?$", re.I)
_SLUG_SAFE_RE = re.compile(r"^[A-Za-z0-9_-]{1,200}$")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")

# Only a plural predicate waives both sides of «и»: «Нужен купон и промокод не нужен» still requires a coupon.
_DISCOUNT_CODE = r"(?:купон|промо[ -]?код)"
_CODE_GENITIVE = rf"{_DISCOUNT_CODE}(?:а|ов)"
_CODE_NOUN = rf"{_DISCOUNT_CODE}(?:а|ов)?"
_SINGULAR_SUBJECT = rf"{_CODE_NOUN}(?: или {_CODE_NOUN})?"
_PLURAL_SUBJECT = rf"{_DISCOUNT_CODE}ы?(?: (?:и|или) {_DISCOUNT_CODE}ы?)?"
_SINGULAR_WAIVER = r"не (?:требуется|нужен)"
_PLURAL_WAIVER = r"не (?:требуются|нужны)"
_WAIVED_CODES_RE = re.compile(
    rf"\b(?:без {_CODE_GENITIVE}(?: (?:и|или) {_CODE_GENITIVE})?"
    rf"|{_SINGULAR_SUBJECT} {_SINGULAR_WAIVER}|{_SINGULAR_WAIVER} {_SINGULAR_SUBJECT}"
    rf"|{_PLURAL_SUBJECT} {_PLURAL_WAIVER}|{_PLURAL_WAIVER} {_PLURAL_SUBJECT})\b",
    re.I,
)
_CONDITIONAL_RE = re.compile(
    rf"(?:от\s+\d+|клуб|х5|x5|корзин|подпис|пакет|при\s+покупк|бонус|(?<!без )\b(?:карт|{_DISCOUNT_CODE}))",
    re.I,
)
_SERVICEPIPE_QUERY_RE = re.compile(r"[?&]oirutpsp(?:ca|sc|id)=", re.I)
_SERVICEPIPE_BODY_RE = re.compile(
    r"servicepipe\.tech|sp_rotated_captcha|js-challenge-loader|id_spinner|разверните картинку правильно|/xpvnsulc/",
    re.I,
)

_AVAILABLE_STATES = frozenset({"many", "few", "enough", "in_stock", "available"})
_UNAVAILABLE_STATES = frozenset({"none", "empty", "out_of_stock", "absent", "unavailable"})


# START_CONTRACT: extract_product_id
# PURPOSE: Validate a bare positive PLU code or PAGE_HOSTS-checked perekrestok.ru product URL.
# INPUTS: Caller-supplied raw string (digits or URL/path).
# OUTPUTS: Validated positive digit string (2..12 digits, no leading zero), or None on malformed/off-host/fetch-only/bad-port input.
# SIDE_EFFECTS: None.
# END_CONTRACT: extract_product_id
def extract_product_id(raw: str) -> str | None:
    """Pull a validated positive numeric PLU from a bare code or PAGE_HOSTS Perekrestok URL."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or len(text) > 500 or _CTRL_RE.search(text):
        return None
    if ".." in text or "%2e" in text.lower() or "\\" in text or "@" in text:
        return None
    if _BARE_PLU_RE.fullmatch(text):
        return text
    try:
        parts = urllib.parse.urlsplit(text)
    except ValueError:
        return None
    if text.startswith("/") and not text.startswith("//"):
        path = parts.path
    elif url_on_hosts(text, PAGE_HOSTS, allow_schemeless=True):
        parsed = parts if parts.scheme else urllib.parse.urlsplit("https://" + text)
        if parsed.username or parsed.password:
            return None
        host = (parsed.hostname or "").lower()
        if not host or host.startswith(".") or host.endswith(".") or ".." in host:
            return None
        try:
            port = parsed.port
        except ValueError:
            return None
        scheme = parsed.scheme.lower()
        if port is not None and not ((scheme == "https" and port == 443) or (scheme == "http" and port == 80)):
            return None
        path = parsed.path
    else:
        return None

    for pattern in (_PAGE_PRODUCT_RE, _LEGACY_CAT_RE, _API_PRODUCT_RE):
        if match := pattern.fullmatch(path):
            return match.group(1)
    return None


def build_card_url(product_id: str, slug: str | None = None) -> str:
    """Build canonical public product URL on ``www.perekrestok.ru``."""
    clean_slug = slug.strip() if isinstance(slug, str) and _SLUG_SAFE_RE.fullmatch(slug.strip()) else ""
    if clean_slug:
        return f"{SITE_BASE}/product/{clean_slug}--{product_id}"
    return f"{SITE_BASE}/product/--{product_id}"


def build_card_api_url(product_id: str) -> str:
    """Build same-origin customer API card URL from validated numeric digits only."""
    return f"{API_BASE}/catalog/product/plu{product_id}"


def build_search_body(query: str, *, page: int = 1, limit: int = 20, sort: str = "relevance") -> dict[str, Any]:
    """Build POST body for ``/api/customer/1.4.1.0/catalog/product/feed``."""
    order_by, order_dir = SORT_MAP.get(sort, ("relevance", "desc"))
    return {
        "filter": {"textQuery": query.strip()},
        "page": page,
        "perPage": limit,
        "orderBy": order_by,
        "orderDirection": order_dir,
    }


# END_BLOCK_HOSTS_AND_URLS


# START_BLOCK_SAFE_COERCERS
def _clean_text(raw: Any, *, max_len: int = 500) -> str | None:
    """Safely extract clean text without Python container ``repr()`` leaks."""
    if raw is None or isinstance(raw, (bool, int, float)):
        return None
    text = R.flatten_text(raw)
    if not text:
        return None
    cleaned = " ".join(text.replace("\u00a0", " ").replace("\u202f", " ").split())
    if not cleaned:
        return None
    return cleaned[:max_len]


def _kopecks_to_rub(raw: Any) -> float | None:
    """Convert positive integer kopecks to rubles safely (None on 0/negative/bool/overflow)."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        if raw <= 0 or raw > 10**12:
            return None
        return round(raw / 100.0, 2)
    if isinstance(raw, float):
        if not math.isfinite(raw) or not raw.is_integer() or raw <= 0 or raw > 1e12:
            return None
        return round(raw / 100.0, 2)
    if isinstance(raw, str):
        text = raw.strip()
        if not text or len(text) > 15 or not text.isdecimal():
            return None
        val = int(text)
        return round(val / 100.0, 2) if 0 < val <= 10**12 else None
    return None


def _rating_from_500(raw: Any) -> float | None:
    """Normalize Perekrestok 0..500 rating integer to 0..5.0 star scale."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        if isinstance(raw, int) and (raw <= 0 or raw > 500):
            return None
        fval = float(raw)
        if not math.isfinite(fval) or fval <= 0 or fval > 500.0:
            return None
        return round(fval / 100.0, 2) if fval > 5.0 else round(fval, 2)
    return None


def _safe_count(raw: Any) -> int | None:
    """Overflow-safe non-negative integer coercion."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if 0 <= raw <= 10**11 else None
    if isinstance(raw, float):
        if not math.isfinite(raw) or raw < 0 or raw > 1e11:
            return None
        return int(raw)
    if isinstance(raw, str):
        if len(raw) > 32:
            return None
        val = R.coerce_int(raw)
        return val if val is not None and 0 <= val <= 10**11 else None
    return None


def _safe_positive_int(raw: Any, *, max_val: int = 10**7) -> int | None:
    val = _safe_count(raw)
    return val if val is not None and 0 < val <= max_val else None


def _safe_plu(raw: Any) -> str | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return str(raw) if 10 <= raw < 10**12 else None
    if isinstance(raw, str):
        text = raw.strip()
        return text if _BARE_PLU_RE.fullmatch(text) else None
    return None


def _resolve_image_url(img_obj: Any, *, size: str = "400x400-fit") -> str | None:
    if not isinstance(img_obj, dict):
        return None
    pub = img_obj.get("publicUrl")
    if isinstance(pub, str) and pub.strip():
        checked = page_link(pub, SITE_BASE, IMAGE_HOSTS)
        if checked:
            return checked
    tmpl = img_obj.get("cropUrlTemplate")
    if isinstance(tmpl, str) and tmpl.strip():
        filled = tmpl.replace("%s", size)
        checked = page_link(filled, SITE_BASE, IMAGE_HOSTS)
        if checked:
            return checked
    return None


# END_BLOCK_SAFE_COERCERS


# START_BLOCK_WALL_AND_NOT_FOUND
def is_servicepipe_wall(body_text: str = "", *, url: str = "", title: str = "") -> bool:
    """Detect positive ServicePipe challenge/redirect markers on home page or API responses."""
    if on_bot_check_page(url):
        return True
    if url and _SERVICEPIPE_QUERY_RE.search(url):
        return True
    tl = title.lower()
    if "доступ ограничен" in tl or "servicepipe" in tl:
        return True
    return bool(body_text and len(body_text) < 200_000 and _SERVICEPIPE_BODY_RE.search(body_text[:4000]))


def is_not_found_payload(payload: Any) -> bool:
    """Detect upstream Perekrestok ``NOT_FOUND_HTTP_EXCEPTION`` JSON envelope."""
    if not isinstance(payload, dict):
        return False
    err = payload.get("error")
    if not isinstance(err, dict):
        return False
    code = err.get("code")
    return isinstance(code, str) and "NOT_FOUND" in code.upper()


# END_BLOCK_WALL_AND_NOT_FOUND


# START_BLOCK_PRICES_AND_UNITS
def _availability_from_item(item: dict[str, Any]) -> bool | None:
    state = _clean_text(item.get("balanceState"), max_len=40)
    if state:
        sl = state.lower()
        if sl in _AVAILABLE_STATES:
            return True
        if sl in _UNAVAILABLE_STATES:
            return False
    stock = _safe_count(item.get("balanceStock"))
    if stock is not None:
        return stock > 0
    return None


def _has_discount_restriction(label: str | None) -> bool:
    """Check only the remaining terms; keep the original wording for any conditional quote."""
    return bool(label and _CONDITIONAL_RE.search(_WAIVED_CODES_RE.sub(" ", label)))


# START_CONTRACT: resolve_price_tag
# PURPOSE: Bind quantity, club and coupon terms to the quoted discount, never to an ordinary sale.
# INPUTS: priceTag dict and resolved availability flag.
# OUTPUTS: (price_rub, old_price_rub, card_price_rub, promo_condition); all None when is_available is False.
# SIDE_EFFECTS: None.
# END_CONTRACT: resolve_price_tag
def resolve_price_tag(
    price_tag: Any,
    *,
    is_available: bool | None,
) -> tuple[float | None, float | None, float | None, str | None]:
    """Resolve ``(price_rub, old_price_rub, card_price_rub, promo_condition)`` from ``priceTag``."""
    if is_available is False or not isinstance(price_tag, dict):
        return None, None, None, None

    price = _kopecks_to_rub(price_tag.get("price"))
    gross = _kopecks_to_rub(price_tag.get("grossPrice"))
    raw_unit = price_tag.get("unitPriceWithConditionalDiscount")
    cond_unit = _kopecks_to_rub(raw_unit)
    raw_min = price_tag.get("discountMinimumAmount")
    min_amt = _safe_count(raw_min)
    raw_condition = price_tag.get("discountCondition")
    cond_txt = _clean_text(raw_condition, max_len=100)

    # A badge and a minimum qualify the same price. Never certify a rounded count or
    # the first fragment of a structured condition as the complete terms.
    minimum = None
    invalid_minimum = raw_min is not None and (
        min_amt is None
        or (isinstance(raw_min, float) and not raw_min.is_integer())
        or (isinstance(raw_min, str) and not raw_min.strip().isdecimal())
    )
    if invalid_minimum:
        minimum = "минимальное количество не уточнено"
    elif min_amt is not None and min_amt >= 2:
        minimum = f"от {min_amt} шт"
    label = cond_txt if raw_condition is None or isinstance(raw_condition, str) else "условия не уточнены"
    if minimum and label != minimum:
        label = f"{label}; {minimum}" if label else minimum

    if cond_unit is not None:
        old = gross if (gross is not None and price is not None and gross > price) else None
        return price, old, cond_unit, label or "Х5 Клуб / акция"

    # Without a separate unit quote the terms qualify price itself. An unreadable minimum is not zero.
    explicit_condition = _has_discount_restriction(cond_txt)
    if explicit_condition or minimum is not None:
        # A malformed separate quote is not evidence for the alternate layout. A lone gross
        # amount could be a struck price, not the price paid without the discount.
        if raw_unit is not None or price is None:
            return None, None, None, label
        if gross is not None and gross > price and (explicit_condition or not invalid_minimum):
            return gross, None, price, label
        return None, None, price, label

    old = gross if (gross is not None and price is not None and gross > price) else None
    return price, old, None, None


def parse_master_data(
    master_data: Any,
) -> tuple[str | None, bool, int | None, int | None, str | None]:
    """Resolve ``(unit, is_weighted, weight_g, volume_ml, package_text)`` from ``masterData``."""
    if not isinstance(master_data, dict):
        return None, False, None, None, None
    unit_name = _clean_text(master_data.get("unitName"), max_len=30)
    unit_code = master_data.get("unit")
    is_weighted = (isinstance(unit_code, int) and not isinstance(unit_code, bool) and unit_code == 2) or bool(
        unit_name and unit_name.lower() in {"кг", "100 г", "г"}
    )
    unit = unit_name or ("кг" if is_weighted else "шт")
    weight_g = _safe_positive_int(master_data.get("weight"))
    volume_ml = _safe_positive_int(master_data.get("volume"))
    quantum = _safe_positive_int(master_data.get("quantum"))

    if is_weighted:
        if unit == "кг" and quantum is not None:
            package_text: str | None = f"цена за 1 кг (шаг {quantum} г)"
        else:
            package_text = f"цена за {unit}"
    else:
        parts: list[str] = []
        if weight_g is not None:
            parts.append(f"{weight_g} г")
        if volume_ml is not None:
            parts.append(f"{volume_ml} мл")
        package_text = " / ".join(parts) if parts else None

    return unit, is_weighted, weight_g, volume_ml, package_text


# END_BLOCK_PRICES_AND_UNITS


# START_BLOCK_PUBLIC_PARSERS
def parse_search_feed(
    payload: dict[str, Any],
    *,
    limit: int = 48,
) -> tuple[list[PerekrestokSearchItemOut], bool]:
    """Parse ``POST /catalog/product/feed`` response into ``(items, has_next_page)``."""
    content = payload.get("content") if isinstance(payload, dict) else None
    if not isinstance(content, dict):
        return [], False
    raw_items = content.get("items")
    if not isinstance(raw_items, list):
        return [], False

    raw_pag = content.get("paginator")
    paginator: dict[str, Any] = raw_pag if isinstance(raw_pag, dict) else {}
    has_next = bool(paginator.get("nextPageExists") is True)

    out: list[PerekrestokSearchItemOut] = []
    for item in raw_items[: max(0, limit)]:
        if not isinstance(item, dict):
            continue
        raw_md = item.get("masterData")
        md: dict[str, Any] = raw_md if isinstance(raw_md, dict) else {}
        plu = _safe_plu(md.get("plu")) or _safe_plu(item.get("plu"))
        slug = _clean_text(md.get("slug"), max_len=200)
        avail = _availability_from_item(item)
        price_rub, old_price_rub, card_price_rub, promo_condition = resolve_price_tag(
            item.get("priceTag"), is_available=avail
        )
        unit, is_weighted, weight_g, volume_ml, package_text = parse_master_data(md)
        out.append(
            PerekrestokSearchItemOut(
                product_id=plu,
                title=_clean_text(item.get("title"), max_len=300),
                price_rub=price_rub,
                old_price_rub=old_price_rub,
                card_price_rub=card_price_rub,
                promo_condition=promo_condition,
                unit=unit,
                is_weighted=is_weighted,
                weight_g=weight_g,
                volume_ml=volume_ml,
                package_text=package_text,
                rating=_rating_from_500(item.get("rating")),
                rating_count=_safe_count(item.get("ratingCount")),
                review_count=_safe_count(item.get("reviewCount")),
                is_available=avail,
                url=build_card_url(plu, slug) if plu else None,
                image_url=_resolve_image_url(item.get("image"), size="400x400-fit"),
            )
        )
    return out, has_next


_FEATURE_ROWS_LIMIT = 20
_DISPLAY_VALUES_LIMIT = 4
_DISPLAY_ITEM_CHARS = 80
# Only explicit ingredient or warning headings can accumulate values from different rows.
# Joining conflicting descriptions (e.g. two coffee varieties) would invent a single fact.
_DECLARATION_HEADING = re.compile(
    r"(?:полный )?состав|ингредиенты|ingredients|аллергены|allergens|"
    r"возможные? следы|следы аллергенов|possible traces|возможно (?:наличие|присутствие)(?: следов)?|"
    r"может содержать в незначительных количествах|"
    r"(?:содержит|(?:может|могут) (?:также )?содержать)(?: следы(?: аллергенов)?)?|"
    r"(?:contains|(?:may|might|can) (?:also )?contain)(?: traces of)?"
)


# START_CONTRACT: _extract_brand_and_features
# PURPOSE: Never promote disputed attributes or turn missed or conflicting warnings into evidence of absence.
# INPUTS: Native card content with grouped feature items.
# OUTPUTS: Brand, public features and whether any declarations were lost or disputed.
# SIDE_EFFECTS: None.
# END_CONTRACT: _extract_brand_and_features
def _extract_brand_and_features(content: dict[str, Any]) -> tuple[str | None, dict[str, str], bool]:
    brand: str | None = None
    primary_info = content.get("primaryInfo")
    if isinstance(primary_info, list):
        for entry in primary_info:
            if not isinstance(entry, dict):
                continue
            sub = (_clean_text(entry.get("subTitle"), max_len=40) or "").lower()
            if sub == "бренд":
                brand = _clean_text(entry.get("title"), max_len=120)
                if brand:
                    break

    # Do not flatten a nested object into one apparently complete (or private) display value.
    incomplete = False

    def feature_text(raw: object, limit: int) -> str:
        nonlocal incomplete
        text = " ".join(raw.split()) if isinstance(raw, str) else ""
        if not text or len(text) > limit:
            incomplete = True
        return text[:limit]

    labels: dict[str, tuple[str, list[str]]] = {}
    groups = content.get("features")
    remaining = _FEATURE_ROWS_LIMIT
    if isinstance(groups, list):
        for group in groups:
            if not remaining:
                incomplete = True
                break
            items = group.get("items") if isinstance(group, dict) else None
            if not isinstance(items, list) or not items:
                incomplete = True
                continue
            # Count native rows before collapsing duplicates or deriving the brand.
            if len(items) > remaining:
                incomplete = True
            for entry in items[:remaining]:
                remaining -= 1
                if not isinstance(entry, dict):
                    incomplete = True
                    continue
                key = feature_text(entry.get("title"), 60)
                disp = entry.get("displayValues")
                if isinstance(disp, list):
                    if len(disp) > _DISPLAY_VALUES_LIMIT:
                        incomplete = True
                    values = [feature_text(v, _DISPLAY_ITEM_CHARS) for v in disp[:_DISPLAY_VALUES_LIMIT]]
                else:
                    values = [feature_text(disp, 120)]
                values = [v for v in values if v]
                if not key or not values:
                    incomplete = True
                    continue
                # Match the advisor’s heading normalization, including a trailing colon.
                name = " ".join(normalize_text(key).casefold().replace("ё", "е").split()).removesuffix(":").rstrip()
                if name in labels:
                    original, previous = labels[name]
                    if previous == values:
                        continue
                    incomplete = True
                    if not _DECLARATION_HEADING.fullmatch(name):
                        # Keep the empty slot so a third occurrence cannot revive a disputed fact.
                        labels[name] = original, []
                        continue
                    key = original
                    combined = (previous + values)[:_DISPLAY_VALUES_LIMIT]
                    values = [v[:_DISPLAY_ITEM_CHARS] for v in combined]
                labels[name] = key, values

    # The card can be consumed without its separate warnings. Remove only the negative
    # declaration at the point of loss, independent of which of the groups came first.
    if incomplete:
        labels.pop("не содержит следов", None)
    features = {key: ", ".join(values) for key, values in labels.values() if values}
    if brand is None:
        brand = next((value for key, value in features.items() if key.lower() == "бренд"), None)
    return brand, features, incomplete


def parse_card_payload(
    payload: dict[str, Any],
    *,
    requested_id: str,
    tier: str,
) -> tuple[PerekrestokCardResponse, list[str]]:
    """Parse ``GET /catalog/product/plu<plu>`` into ``(PerekrestokCardResponse, warnings)``."""
    content = payload.get("content") if isinstance(payload, dict) else None
    if not isinstance(content, dict):
        content = {}
    raw_md = content.get("masterData")
    md: dict[str, Any] = raw_md if isinstance(raw_md, dict) else {}
    raw_plu = content.get("plu") if content.get("plu") is not None else md.get("plu")
    if raw_plu is not None:
        parsed_plu = _safe_plu(raw_plu)
        if parsed_plu is None or parsed_plu != requested_id:
            raise ValueError(f"Perekrestok card PLU mismatch: expected {requested_id!r}, got {raw_plu!r}")
        plu = parsed_plu
    else:
        plu = requested_id
    slug = _clean_text(md.get("slug"), max_len=200)
    avail = _availability_from_item(content)
    price_rub, old_price_rub, card_price_rub, promo_condition = resolve_price_tag(
        content.get("priceTag"), is_available=avail
    )
    unit, is_weighted, weight_g, volume_ml, package_text = parse_master_data(md)
    brand, features, incomplete = _extract_brand_and_features(content)

    cat_obj = content.get("primaryCategory")
    category = _clean_text(cat_obj.get("title"), max_len=120) if isinstance(cat_obj, dict) else None

    warnings: list[str] = []
    if incomplete:
        warnings.append("info:incomplete_labels: Perekrestok features are incomplete or conflicting")
    if avail is not False and price_rub is None:
        if card_price_rub is not None:
            warnings.append(
                "info:card_price_only: card exposes only a conditional X5 Club/promo price without an everyday "
                "single-unit price; price_rub kept null"
            )
        elif avail is True:
            warnings.append(
                "in_stock_no_price: card is available but no regular price was parsed — upstream shape may have moved"
            )
        else:
            warnings.append("no_card_price: card has no readable regular price and availability could not be verified")

    result = PerekrestokCardResponse(
        product_id=plu,
        title=_clean_text(content.get("title"), max_len=300),
        brand=brand,
        price_rub=price_rub,
        old_price_rub=old_price_rub,
        card_price_rub=card_price_rub,
        promo_condition=promo_condition,
        unit=unit,
        is_weighted=is_weighted,
        weight_g=weight_g,
        volume_ml=volume_ml,
        package_text=package_text,
        rating=_rating_from_500(content.get("rating")),
        rating_count=_safe_count(content.get("ratingCount")),
        review_count=_safe_count(content.get("reviewCount")),
        is_available=avail,
        category=category,
        description=_clean_text(content.get("description"), max_len=1200),
        features=features,
        url=build_card_url(plu, slug),
        image_url=_resolve_image_url(content.get("primaryImage"), size="800x800-fit"),
        tier_used=tier,
    )
    return result, warnings


# END_BLOCK_PUBLIC_PARSERS
